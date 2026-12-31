#!/usr/bin/env python3
"""QuarkGroupSave - fnOS native app backend.

Polls one or more Quark "快传" group conversations using a web-login Cookie,
stores messages locally in SQLite, and serves a web UI over a Unix socket for
the fnOS unified gateway (or an optional TCP port for local development).

Zero third-party dependencies: Python 3 standard library only.
"""
import argparse
import json
import os
import pwd
import re
import signal
import socket
import sqlite3
import struct
import sys
import threading
import time
import urllib.error
from datetime import datetime, timedelta
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from extract import compile_keywords, extract_resources, match_keywords
from quark_save import (
    DEFAULT_SAVE_ROOT, FILE_TYPES, AuthExpiredError, DriveClient, SaveError,
    compile_task_patterns, fetch_avatar, get_account_info, join_save_path, norm_dir, save_resource, unify_names,
)

HOST = "https://drive-social-api.quark.cn"
ORIGIN = "https://pan.quark.cn"
MSG_LIST = "/1/clouddrive/chat/conv/msg/list"
CONV_LIST = "/1/clouddrive/chat/conv/list"
PREFIX = "/app/com-quarkgroupsave-app"
UI_DIR = Path(__file__).resolve().parent / "ui"
GROUP_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def _detect_version():
    """Version from env, repo VERSION file, or packaged manifest."""
    env = os.environ.get("QUARKGROUPSAVE_VERSION", "").strip()
    if env:
        return env
    base = Path(__file__).resolve().parent
    for cand in (base / "VERSION", base.parent / "VERSION", base.parent.parent / "VERSION"):
        try:
            v = cand.read_text("utf-8").strip()
        except OSError:
            continue
        if v:
            return v
    for cand in (base.parent / "manifest", base.parent.parent / "manifest"):
        try:
            for line in cand.read_text("utf-8").splitlines():
                if line.startswith("version="):
                    return line.split("=", 1)[1].strip()
        except OSError:
            continue
    return "dev"


VERSION = _detect_version()


class AuthError(Exception):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


def api_call(path, cookie, body=None):
    if not cookie.strip():
        raise AuthError("Cookie 未配置")
    headers = {
        "Cookie": cookie,
        "Origin": ORIGIN,
        "Referer": ORIGIN + "/",
        "Accept": "application/json",
        "User-Agent": "Mozilla/5.0",
    }
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json; charset=utf-8"
        data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        f"{HOST}{path}?pr=ucpro&fr=pc", data=data, headers=headers, method="POST"
    )
    try:
        with OPENER.open(req, timeout=20) as resp:
            raw = resp.read(16 << 20)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise AuthError("Cookie 已失效，请重新登录 pan.quark.cn 并更新 Cookie") from e
        raise RuntimeError(f"HTTP {e.code}") from e
    except TimeoutError as e:
        raise RuntimeError("请求超时") from e
    try:
        parsed = json.loads(raw)
    except ValueError as e:
        raise RuntimeError("响应不是合法 JSON") from e
    if parsed.get("code") != 0:
        if parsed.get("code") == 31001:
            raise AuthError("Cookie 已失效，请重新登录 pan.quark.cn 并更新 Cookie")
        raise RuntimeError(f"api code={parsed.get('code')} message={parsed.get('message')}")
    return parsed.get("data") or {}


def fetch_latest(cookie, conv_id, conv_type, size):
    data = api_call(MSG_LIST, cookie, {
        "conversation_id": conv_id,
        "conversation_type": conv_type,
        "size": size,
    })
    out = []
    for m in data.get("msgs", []):
        send_user = (m.get("extra") or {}).get("custom_extra", {}).get("send_user", {}) or {}
        sender = send_user.get("author_name") or m.get("send_user_id") or "未知"
        out.append({
            "conversation_id": str(m.get("conversation_id") or conv_id),
            "msg_seq": m.get("msg_seq"),
            "msg_time": m.get("msg_time"),
            "content": m.get("content") or "",
            "sender": sender,
            "msg_type": m.get("msg_type", 0),
        })
    return out


def fetch_with_gap_fill(cookie, conv_id, conv_type, base_size, prev_max):
    """Fetch messages, enlarging size on the fly when the window drops prev_max.

    The chat API returns only the most recent `size` messages (no pagination).
    If the last seen max seq is no longer in the returned window and the window
    is full, messages were lost since the previous poll, so we retry with a
    larger size until prev_max is covered, the window is not full (history end),
    or MAX_FETCH_SIZE is reached. Returns (msgs, used_size, expanded).
    """
    size = max(1, int(base_size or 50))
    expanded = 0
    while True:
        msgs = fetch_latest(cookie, conv_id, conv_type, size)
        seqs = {m["msg_seq"] for m in msgs}
        if prev_max is None or prev_max in seqs or len(msgs) < size:
            return msgs, size, expanded
        if size >= MAX_FETCH_SIZE:
            return msgs, size, expanded
        size = min(MAX_FETCH_SIZE, size * 2)
        expanded += 1


CONV_META = "/1/clouddrive/chat/conv/meta"
_NAME_CACHE = {}  # conv_id -> 群名，避免重复请求 conv/meta


def _pick_name(*candidates):
    for v in candidates:
        if isinstance(v, str) and v.strip():
            return v.strip()
        if isinstance(v, dict):
            inner = _pick_name(v.get("name"), v.get("title"), v.get("group_name"), v.get("conv_name"))
            if inner:
                return inner
    return ""


def fetch_conv_name(cookie, conv_id, conv_type):
    """Best-effort group name via conv/meta; never fails the caller."""
    if conv_id in _NAME_CACHE:
        return _NAME_CACHE[conv_id]
    try:
        d = api_call(CONV_META, cookie, {"conversation_id": conv_id, "conversation_type": conv_type})
    except Exception:
        return ""
    name = _pick_name(
        d.get("name"), d.get("title"), d.get("group_name"), d.get("conv_name"),
        d.get("default_name"), d.get("meta"),
    )
    if name:
        _NAME_CACHE[conv_id] = name
    return name


def list_conversations(cookie):
    """List conversations under the account: [{id, type, name}]."""
    data = api_call(CONV_LIST, cookie, {"order_field": "msg_pos", "order": "desc", "size": 50})
    out, seen = [], set()
    for item in data.get("conversations", []):
        nm = item.get("new_msg") or {}
        cid = nm.get("conversation_id")
        if cid is None:
            cid = item.get("conversation_id")
        if cid is None:
            continue
        cid = str(cid)
        if cid in seen:
            continue
        seen.add(cid)
        ctype = nm.get("conversation_type") or item.get("conversation_type") or 2
        name = _pick_name(
            item.get("name"), item.get("title"), item.get("group_name"), item.get("conv_name"),
            nm.get("name"), nm.get("title"),
        )
        if not name:
            name = fetch_conv_name(cookie, cid, ctype)
        out.append({"id": cid, "type": int(ctype), "name": name})
    return out


MAX_FETCH_SIZE = 500    # 检测到消息缺口时自动扩大的请求条数上限
# 请求条数自适应参数：根据窗口重叠度在空闲时逐步回落扩大后的条数
ADAPT_IDLE_THRESHOLD = 0.70   # 重叠 >= 70%：空闲，可回落请求条数
ADAPT_SHRINK = 0.6
ADAPT_MIN_HITS = 2            # 连续命中阈值这么多次才回落


DEFAULT_RETENTION_DAYS = 30  # 默认保留最近 30 天消息

WEEKDAY_NAMES = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]


def default_schedule():
    """默认定时计划：每天 6/7/8/18/19/20 点整点请求，其余时间不请求。"""
    return {"weekdays": [],
            "points": ["06:00", "07:00", "08:00", "18:00", "19:00", "20:00"]}


def _parse_time_point(raw):
    """Parse 'H:MM' / 'HH:MM' (or bare 'H' as H:00) into a normalized 'HH:MM'."""
    s = str(raw).strip()
    m = re.fullmatch(r"(\d{1,2})(?::(\d{1,2}))?", s)
    if not m:
        raise ValueError(f"定时时间点格式不合法：{s}（示例：06:30、19:00）")
    h, minute = int(m.group(1)), int(m.group(2) or 0)
    if not 0 <= h <= 23 or not 0 <= minute <= 59:
        raise ValueError(f"定时时间点超出范围：{s}")
    return f"{h:02d}:{minute:02d}"


def validate_schedule(raw):
    """Validate/normalize schedule config; empty weekdays means every day.

    points: list of 'HH:MM' strings, each point can have its own minute.
    Compatible with legacy hours+minute config (converted to points).
    """
    if raw is None:
        return default_schedule()
    if not isinstance(raw, dict):
        raise ValueError("定时计划格式不合法")

    def int_list(v, lo, hi, label):
        if v is None or v == "":
            return []
        parts = (re.split(r"[\n\r,，;；、\s]+", v) if isinstance(v, str)
                 else list(v) if isinstance(v, (list, tuple)) else None)
        if parts is None:
            raise ValueError(f"{label}格式不合法")
        out = []
        for x in parts:
            if x is None or x == "":
                continue
            try:
                n = int(x)
            except (TypeError, ValueError) as e:
                raise ValueError(f"{label}必须是整数") from e
            if not lo <= n <= hi:
                raise ValueError(f"{label}必须在 {lo}~{hi} 之间")
            if n not in out:
                out.append(n)
        return sorted(out)

    weekdays = int_list(raw.get("weekdays"), 0, 6, "定时计划的星期")
    if "points" in raw and raw["points"] is not None:
        raw_points = (re.split(r"[\n\r,，;；、\s]+", raw["points"]) if isinstance(raw["points"], str)
                      else list(raw["points"]) if isinstance(raw["points"], (list, tuple)) else None)
        if raw_points is None:
            raise ValueError("定时计划的时间点格式不合法")
        points = sorted({_parse_time_point(x) for x in raw_points if x not in (None, "")})
    else:
        # 兼容旧版 hours + minute 配置
        hours = int_list(raw.get("hours"), 0, 23, "定时计划的小时")
        try:
            minute = int(raw.get("minute") or 0)
        except (TypeError, ValueError) as e:
            raise ValueError("定时计划的分钟必须是整数") from e
        if not 0 <= minute <= 59:
            raise ValueError("定时计划的分钟必须在 0~59 之间")
        points = [f"{h:02d}:{minute:02d}" for h in hours]
    return {
        "weekdays": weekdays,
        "points": points,
    }


def next_scheduled_ts(schedule, after_ts=None):
    """Epoch seconds of the next scheduled trigger strictly after after_ts (local time)."""
    if not schedule or not schedule.get("points"):
        return None
    after_ts = time.time() if after_ts is None else after_ts
    points = sorted({_parse_time_point(p) for p in schedule["points"]})
    weekdays = set(schedule.get("weekdays") or [])
    base = datetime.fromtimestamp(after_ts).replace(second=0, microsecond=0)
    for delta in range(0, 8):
        day = base + timedelta(days=delta)
        if weekdays and day.weekday() not in weekdays:
            continue
        for point in points:
            h, minute = (int(x) for x in point.split(":"))
            cand = day.replace(hour=h, minute=minute, second=0, microsecond=0).timestamp()
            if cand > after_ts:
                return cand
    return None


def describe_schedule(schedule):
    """Human-readable description of the current schedule."""
    days = (schedule or {}).get("weekdays") or []
    day_text = "、".join(WEEKDAY_NAMES[d] for d in sorted(days)) if days else "每天"
    points = (schedule or {}).get("points") or []
    if not points:
        return f"{day_text}（未设置请求时间点）"
    return f"{day_text} " + "、".join(sorted(points))


def default_config():
    return {
        "cookie": "", "groups": [],
        "schedule": default_schedule(),
        "fetch_size": 50, "retention_days": DEFAULT_RETENTION_DAYS,
        "keywords": "", "tasks": [], "save_roots": [DEFAULT_SAVE_ROOT],
    }


def validate_task(t, save_roots=None):
    """Validate one auto-save task definition."""
    tid = str(t.get("id") or "").strip()
    if not tid or not GROUP_ID_RE.fullmatch(tid):
        raise ValueError(f"任务 ID 不合法：{tid}")
    name = str(t.get("name") or "").strip() or tid
    keywords = (t.get("keywords") or "").strip()
    # 任务名称本身也作为匹配关键字，需与填写的关键字一并校验正则合法性
    compile_keywords("\n".join(x for x in (name, keywords) if x))
    roots = list(save_roots or [DEFAULT_SAVE_ROOT])
    raw_base = str(t.get("base_dir") or "").strip()
    savepath = norm_dir(t.get("savepath") or "")
    if raw_base:
        # 明确选了主目录：最终目录 = 主目录 / 任务名称
        base_dir = norm_dir(raw_base)
        if base_dir == "/":
            base_dir = DEFAULT_SAVE_ROOT
        savepath = join_save_path(base_dir, name)
    else:
        # 兼容旧配置（无 base_dir）：沿用原 savepath，推断所属主目录
        if not savepath or savepath == "/":
            base_dir = roots[0]
            savepath = join_save_path(base_dir, name)
        else:
            cands = [r for r in roots if savepath == r or savepath.startswith(r + "/")]
            base_dir = max(cands, key=len) if cands else roots[0]
    pattern = (t.get("pattern") or "").strip()
    replace = (t.get("replace") or "").strip()
    compile_task_patterns(pattern, replace)
    raw_keep_n = t.get("keep_latest_n")
    if raw_keep_n in (None, ""):
        raw_keep_n = 3
    try:
        keep_n = int(raw_keep_n)
    except (TypeError, ValueError) as e:
        raise ValueError(f"任务「{name}」的保留文件数必须是整数") from e
    if not 1 <= keep_n <= 999:
        raise ValueError(f"任务「{name}」的保留文件数必须在 1~999 之间")
    raw_types = t.get("file_types")
    if isinstance(raw_types, list):
        candidates = [str(x).strip() for x in raw_types]
    elif isinstance(raw_types, str):
        candidates = [x.strip() for x in re.split(r"[\n\r,，;；]+", raw_types)]
    else:
        candidates = []
    # 空列表 = 不限制格式；只保留已知类型并去重
    file_types = list(dict.fromkeys(x for x in candidates if x in FILE_TYPES))
    return {
        "id": tid,
        "name": name,
        "enabled": bool(t.get("enabled", True)),
        "keywords": keywords,
        "base_dir": base_dir,
        "savepath": savepath,
        "latest_only": bool(t.get("latest_only", False)),
        "recursive": bool(t.get("recursive", False)),
        "keep_latest": bool(t.get("keep_latest", False)),
        "keep_latest_n": keep_n,
        "file_types": file_types,
        "pattern": pattern,
        "replace": replace,
        "ignore_ext": bool(t.get("ignore_ext", True)),
    }


def clean_cookie(raw):
    """Normalize a pasted Cookie header: drop a leading 'Cookie:' label and fold newlines."""
    s = (raw or "").strip()
    if s.lower().startswith("cookie:"):
        s = s[len("cookie:"):].strip()
    return " ".join(s.split())


def validate_config(c):
    c["cookie"] = clean_cookie(c.get("cookie"))
    c["schedule"] = validate_schedule(c.get("schedule"))
    try:
        c["fetch_size"] = int(c.get("fetch_size") or 50)
        c["retention_days"] = int(c.get("retention_days") or DEFAULT_RETENTION_DAYS)
    except (TypeError, ValueError) as e:
        raise ValueError("拉取条数 / 保留天数必须是整数") from e
    if not 1 <= c["fetch_size"] <= 100:
        raise ValueError("fetch_size 必须在 1~100 之间")
    if not 1 <= c["retention_days"] <= 3650:
        raise ValueError("消息保留天数必须在 1~3650 之间")
    c["keywords"] = (c.get("keywords") or "").strip()
    compile_keywords(c["keywords"])  # 校验正则合法性，非法则抛 ValueError
    groups, seen = [], set()
    for g in c.get("groups") or []:
        gid = str(g.get("id") or "").strip()
        name = str(g.get("name") or "").strip()
        if not gid:
            continue
        if not GROUP_ID_RE.fullmatch(gid):
            raise ValueError(f"群聊 ID 格式不合法：{gid}")
        try:
            gtype = int(g.get("type") or 2)
        except (TypeError, ValueError) as e:
            raise ValueError(f"群聊类型不合法：{gid}") from e
        if not 1 <= gtype <= 10:
            raise ValueError(f"群聊类型超出范围：{gid}")
        if gid in seen:
            continue
        seen.add(gid)
        groups.append({"id": gid, "type": gtype, "name": name})
    c["groups"] = groups
    roots = []
    for r in c.get("save_roots") or []:
        nr = norm_dir(r)
        if nr and nr != "/" and nr not in roots:
            roots.append(nr)
    if not roots:
        roots = [DEFAULT_SAVE_ROOT]
    tasks, tseen = [], set()
    for t in c.get("tasks") or []:
        if not isinstance(t, dict):
            raise ValueError("自动转存任务格式不合法")
        vt = validate_task(t, roots)
        if vt["id"] in tseen:
            continue
        tseen.add(vt["id"])
        if vt["base_dir"] not in roots:
            roots.append(vt["base_dir"])
        tasks.append(vt)
    c["tasks"] = tasks
    c["save_roots"] = roots
    return c


class App:
    def __init__(self, data_dir):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.cfg_path = self.data_dir / "config.json"
        self.db_path = self.data_dir / "messages.db"
        self.lock = threading.RLock()
        self.poll_lock = threading.Lock()
        self.task_lock = threading.Lock()
        self.wake = threading.Event()
        self.adapt = {}     # group id -> fetch-size / gap state（请求条数与缺口状态）
        self.last_cleanup = 0.0  # monotonic timestamp of last expired-message cleanup
        self.next_trigger = 0.0  # epoch seconds of next scheduled (fixed-time) poll
        self.account_cache = {}  # cookie -> {"nickname", "avatar", "ts"}
        self.avatar_cache = {"url": "", "data": b"", "ctype": "", "ts": 0.0}  # 头像二进制缓存
        self.cfg = self.load_config()
        self.next_trigger = next_scheduled_ts(self.cfg["schedule"]) or 0.0
        self.db = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS message ("
            "conversation_id TEXT, msg_seq INTEGER, msg_time INTEGER, "
            "content TEXT, sender TEXT, msg_type INTEGER, "
            "PRIMARY KEY (conversation_id, msg_seq))"
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS save_record ("
            "task_id TEXT, url TEXT, status TEXT, detail TEXT, saved_at INTEGER, "
            "PRIMARY KEY (task_id, url))"
        )
        # 每次资源转存的执行明细：什么时间、哪个任务、保存了哪些文件
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS save_log ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "task_id TEXT, task_name TEXT, url TEXT, resource_name TEXT, "
            "status TEXT, files TEXT, saved INTEGER, skipped INTEGER, "
            "renamed INTEGER, note TEXT, saved_at INTEGER)"
        )
        # 每次群聊消息请求记录：什么时间、请求了哪个群、返回/新增几条
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS poll_log ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "conversation_id TEXT, group_name TEXT, requested_at INTEGER, "
            "returned INTEGER, added INTEGER, status TEXT, note TEXT)"
        )
        self.db.commit()
        # 收紧数据库权限；若属主与运行用户不同（如外部恢复数据后靠 ACL 放行），
        # chmod 会报 Operation not permitted，此时文件已可读写，忽略即可，不阻断启动。
        try:
            os.chmod(self.db_path, 0o600)
        except OSError:
            pass
        self.status = {
            "running": True,
            "cookie_ok": bool(self.cfg["cookie"]),
            "cookie_error": "",
            "last_poll": "",
            "groups": {},
            "tasks": {},
        }
        html = (Path(__file__).resolve().parent / "index.html").read_text("utf-8").replace("__PREFIX__", PREFIX)
        ver = ""
        base = Path(__file__).resolve().parent
        for cand in (base.parent / "manifest", base.parent.parent / "manifest", base / "VERSION"):
            try:
                for line in cand.read_text("utf-8").splitlines():
                    if line.startswith("version="):
                        ver = line.split("=", 1)[1].strip()
                        break
                if ver:
                    break
            except OSError:
                pass
        self.html = html.replace("__VERSION__", ver).replace("版本 v", "版本 v" if ver else "")

    def load_config(self):
        if not self.cfg_path.exists():
            return default_config()
        try:
            old = json.loads(self.cfg_path.read_text("utf-8"))
            # 兼容旧版本配置：旧的 interval_sec / 群间隔字段会被忽略，仅保留定点定时计划。
            return validate_config(old)
        except (ValueError, OSError, json.JSONDecodeError) as e:
            print(f"load config failed, using defaults: {e}", file=sys.stderr)
            return default_config()

    def default_adapt(self, base_size=50):
        return {
            "last_overlap": None, "gap": False, "gap_count": 0, "note": "",
            "cur_size": base_size, "size_idle_streak": 0, "last_size": base_size,
        }

    def save_config(self, c):
        c = validate_config(c)
        tmp = self.data_dir / ".config.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(c, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.cfg_path)
        with self.lock:
            self.cfg = c
            self.status["cookie_ok"] = bool(c["cookie"])
            if c["cookie"]:
                self.status["cookie_error"] = ""
            self.next_trigger = next_scheduled_ts(c["schedule"]) or 0.0
            # 配置变更后重置各群的请求条数与缺口状态
            self.adapt = {g["id"]: self.default_adapt(c["fetch_size"])
                          for g in c["groups"]}
        self.wake.set()
        # 保留天数变更时立即清理一次
        self.cleanup_old_messages()
        return c

    def cleanup_old_messages(self):
        """Delete messages and logs older than retention_days."""
        days = self.get_config()["retention_days"]
        cutoff = int(time.time() * 1000) - days * 86400 * 1000
        sec = cutoff // 1000
        with self.lock:
            cur = self.db.execute("DELETE FROM message WHERE msg_time < ?", (cutoff,))
            removed = cur.rowcount
            self.db.execute("DELETE FROM save_log WHERE saved_at < ?", (sec,))
            self.db.execute("DELETE FROM poll_log WHERE requested_at < ?", (sec,))
            self.db.commit()
        return removed

    def cleanup_messages(self, days):
        """Manually delete stored messages older than days (0 = delete all messages)."""
        if days == 0:
            cutoff = None
        elif isinstance(days, int) and 1 <= days <= 3650:
            cutoff = int(time.time() * 1000) - days * 86400 * 1000
        else:
            raise ValueError("清理天数必须是 0（全部）或 1~3650")
        with self.lock:
            if cutoff is None:
                cur = self.db.execute("DELETE FROM message")
            else:
                cur = self.db.execute("DELETE FROM message WHERE msg_time < ?", (cutoff,))
            removed = cur.rowcount
            self.db.commit()
        return removed

    def get_config(self):
        with self.lock:
            return json.loads(json.dumps(self.cfg))

    def get_status(self):
        with self.lock:
            s = json.loads(json.dumps(self.status))
            s["cookie_set"] = bool(self.cfg["cookie"])
            s["total_messages"] = self.db.execute("SELECT COUNT(*) FROM message").fetchone()[0]
            sch = self.cfg["schedule"]
            s["schedule_desc"] = describe_schedule(sch)
            s["next_poll"] = (time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.next_trigger))
                              if self.next_trigger else "")
            return s

    def account_info(self):
        """Cached real nickname/avatar for the current Cookie (5 min TTL, keyed by cookie)."""
        cookie = self.get_config()["cookie"]
        if not cookie:
            return {"ok": False, "nickname": "", "avatar": "", "error": "尚未配置 Cookie"}
        with self.lock:
            hit = self.account_cache.get(cookie)
        if hit and time.time() - hit["ts"] < 300:
            return {"ok": True, "nickname": hit["nickname"], "avatar": hit["avatar"]}
        try:
            info = get_account_info(cookie)
        except AuthExpiredError as e:
            return {"ok": False, "nickname": "", "avatar": "", "error": str(e)}
        except SaveError as e:
            # 网络波动时若有上一次成功缓存则降级展示，避免账号栏变空
            if hit:
                return {"ok": True, "nickname": hit["nickname"], "avatar": hit["avatar"]}
            return {"ok": False, "nickname": "", "avatar": "", "error": str(e)}
        with self.lock:
            self.account_cache = {cookie: {"nickname": info["nickname"],
                                          "avatar": info["avatar"], "ts": time.time()}}
        return {"ok": True, "nickname": info["nickname"], "avatar": info["avatar"]}

    def avatar_blob(self):
        """服务端代取当前账号头像，返回 (bytes, content_type) 或 None。"""
        info = self.account_info()
        url = (info.get("avatar") or "").strip() if info.get("ok") else ""
        if not url:
            return None
        with self.lock:
            hit = dict(self.avatar_cache)
            if hit["url"] == url and hit["data"] and time.time() - hit["ts"] < 600:
                return hit["data"], hit["ctype"]
        try:
            data, ctype = fetch_avatar(url)
        except SaveError:
            if hit["url"] == url and hit["data"]:
                return hit["data"], hit["ctype"]
            return None
        with self.lock:
            self.avatar_cache = {"url": url, "data": data, "ctype": ctype, "ts": time.time()}
        return data, ctype

    def config_response(self):
        c = self.get_config()
        tail = "…" + c["cookie"][-6:] if len(c["cookie"]) > 6 else ""
        return {
            "cookie_set": bool(c["cookie"]),
            "cookie_tail": tail,
            "groups": c["groups"],
            "schedule": c["schedule"],
            "fetch_size": c["fetch_size"],
            "retention_days": c["retention_days"],
            "keywords": c["keywords"],
            "tasks": c["tasks"],
            "save_roots": c["save_roots"],
            "status": self.get_status(),
        }

    def export_backup(self):
        """导出完整备份：配置 + 四张表全部数据（含 Cookie，敏感文件请妥善保管）。"""
        with self.lock:
            tables = {}
            for tbl in ("message", "save_record", "save_log", "poll_log"):
                cur = self.db.execute(f"SELECT * FROM {tbl}")
                cols = [d[0] for d in cur.description]
                rows = cur.fetchall()
                tables[tbl] = {
                    "columns": cols,
                    "rows": [list(r) for r in rows],
                }
            return {
                "format": "quarkgroupsave-backup",
                "version": 1,
                "exported_at": int(time.time()),
                "config": self.get_config(),
                "data": tables,
            }

    def import_backup(self, payload, replace=False):
        """导入备份：恢复配置，并按主键合并（或替换）四张表数据。

        兼容两种输入：
        1) 本应用 export_backup 产出的完整备份（format=quarkgroupsave-backup）；
        2) 直接提供 config.json 对象（仅恢复配置，不含数据）。
        """
        if not isinstance(payload, dict):
            raise ValueError("备份格式不正确")
        fmt = payload.get("format")
        if fmt and fmt != "quarkgroupsave-backup":
            raise ValueError(f"不支持的备份格式：{fmt}")
        raw_cfg = payload.get("config", payload if not fmt else None)
        if not isinstance(raw_cfg, dict):
            raise ValueError("备份里缺少 config 配置")
        cfg = validate_config(dict(raw_cfg))
        data = payload.get("data") or {}
        if not isinstance(data, dict):
            raise ValueError("备份里的 data 格式不正确")
        added = {}
        with self.lock:
            # 先恢复配置（含 Cookie / 群 / 任务 / 定时 / 关键字 / 保留天数）
            tmp = self.data_dir / ".config.import.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False, indent=2)
                f.write("\n")
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.cfg_path)
            self.cfg = cfg
            self.status["cookie_ok"] = bool(cfg["cookie"])
            if cfg["cookie"]:
                self.status["cookie_error"] = ""
            self.next_trigger = next_scheduled_ts(cfg["schedule"]) or 0.0
            self.adapt = {g["id"]: self.default_adapt(cfg["fetch_size"])
                          for g in cfg["groups"]}
            # 合并或替换数据库记录
            for tbl in ("message", "save_record", "save_log", "poll_log"):
                entry = data.get(tbl)
                if not isinstance(entry, dict):
                    continue
                cols = entry.get("columns") or []
                rows = entry.get("rows") or []
                if not isinstance(cols, list) or not isinstance(rows, list) or not cols:
                    continue
                valid = [d[1] for d in self.db.execute(f"PRAGMA table_info({tbl})")]
                sel = [c for c in cols if c in valid]
                if not sel:
                    continue
                placeholders = ",".join("?" for _ in sel)
                verb = "INSERT OR REPLACE" if replace else "INSERT OR IGNORE"
                sql = f"{verb} INTO {tbl} ({','.join(sel)}) VALUES ({placeholders})"
                if replace:
                    self.db.execute(f"DELETE FROM {tbl}")
                n = 0
                for row in rows:
                    if not isinstance(row, (list, tuple)):
                        continue
                    idx = {c: i for i, c in enumerate(cols)}
                    vals = [row[idx[c]] if idx.get(c) is not None and idx[c] < len(row) else None
                            for c in sel]
                    cur = self.db.execute(sql, vals)
                    n += cur.rowcount
                added[tbl] = n
            self.db.commit()
        self.wake.set()
        return {
            "ok": True,
            "config_restored": True,
            "rows": added,
            "status": self.get_status(),
        }

    def list_messages(self, group="", limit=200):
        limit = max(1, min(int(limit or 200), 2000))
        with self.lock:
            if group:
                rows = self.db.execute(
                    "SELECT conversation_id, msg_seq, msg_time, content, sender, msg_type "
                    "FROM message WHERE conversation_id=? ORDER BY msg_time DESC, msg_seq DESC LIMIT ?",
                    (group, limit),
                ).fetchall()
            else:
                rows = self.db.execute(
                    "SELECT conversation_id, msg_seq, msg_time, content, sender, msg_type "
                    "FROM message ORDER BY msg_time DESC, msg_seq DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [dict(zip(
            ("conversation_id", "msg_seq", "msg_time", "content", "sender", "msg_type"), r
        )) for r in rows]

    def list_resources(self, group="", limit=500, keywords=None):
        """Extract resources from stored messages, dedupe by share link (latest wins),
        then filter by keyword regexes; newest first.
        """
        limit = max(1, min(int(limit or 500), 5000))
        with self.lock:
            if group:
                rows = self.db.execute(
                    "SELECT conversation_id, msg_time, content, sender FROM message "
                    "WHERE conversation_id=? ORDER BY msg_time DESC, msg_seq DESC",
                    (group,),
                ).fetchall()
            else:
                rows = self.db.execute(
                    "SELECT conversation_id, msg_time, content, sender FROM message "
                    "ORDER BY msg_time DESC, msg_seq DESC"
                ).fetchall()
        kw_text = self.get_config()["keywords"] if keywords is None else keywords
        patterns = compile_keywords(kw_text)
        best, seen = {}, set()
        for cid, mtime, content, sender in rows:
            for name, url in extract_resources(content):
                if url in seen:
                    continue
                seen.add(url)
                if not match_keywords(name, patterns):
                    continue
                best[url] = {
                    "name": name, "url": url, "msg_time": mtime,
                    "sender": sender, "conversation_id": cid,
                }
        return sorted(best.values(), key=lambda r: r["msg_time"], reverse=True)[:limit]

    def reset_task_records(self, task_id):
        """Clear a task's dedupe records so previously skipped/failed links can be retried.
        Execution history (save_log) is preserved.
        """
        with self.lock:
            cur = self.db.execute("DELETE FROM save_record WHERE task_id=?", (task_id,))
            self.db.commit()
            return cur.rowcount

    def task_records(self, task_id=""):
        with self.lock:
            if task_id:
                rows = self.db.execute(
                    "SELECT task_id, url, status, detail, saved_at FROM save_record "
                    "WHERE task_id=? ORDER BY saved_at DESC LIMIT 200", (task_id,)
                ).fetchall()
            else:
                rows = self.db.execute(
                    "SELECT task_id, url, status, detail, saved_at FROM save_record "
                    "ORDER BY saved_at DESC LIMIT 500"
                ).fetchall()
        return [dict(zip(("task_id", "url", "status", "detail", "saved_at"), r)) for r in rows]

    def task_logs(self, task_id="", limit=200):
        """Return detailed execution logs: when each task saved which files."""
        try:
            limit = max(1, min(int(limit), 1000))
        except (ValueError, TypeError):
            limit = 200
        with self.lock:
            if task_id:
                rows = self.db.execute(
                    "SELECT id, task_id, task_name, url, resource_name, status, "
                    "files, saved, skipped, renamed, note, saved_at FROM save_log "
                    "WHERE task_id=? ORDER BY saved_at DESC, id DESC LIMIT ?",
                    (task_id, limit),
                ).fetchall()
            else:
                rows = self.db.execute(
                    "SELECT id, task_id, task_name, url, resource_name, status, "
                    "files, saved, skipped, renamed, note, saved_at FROM save_log "
                    "ORDER BY saved_at DESC, id DESC LIMIT ?", (limit,)
                ).fetchall()
        cols = ("id", "task_id", "task_name", "url", "resource_name",
                "status", "files", "saved", "skipped", "renamed", "note", "saved_at")
        out = []
        for r in rows:
            d = dict(zip(cols, r))
            try:
                d["files"] = json.loads(d["files"]) if d["files"] else []
            except ValueError:
                d["files"] = []
            out.append(d)
        return out

    def add_poll_log(self, cid, name, requested_at, returned, added, status, note=""):
        """Record one chat-message request (time, group, returned/added counts)."""
        with self.lock:
            self.db.execute(
                "INSERT INTO poll_log (conversation_id, group_name, requested_at, "
                "returned, added, status, note) VALUES (?,?,?,?,?,?,?)",
                (str(cid), name or "", int(requested_at), int(returned),
                 int(added), status, note or ""),
            )
            self.db.commit()

    def poll_logs(self, limit=200):
        """Return chat-request logs, newest first."""
        try:
            limit = max(1, min(int(limit), 1000))
        except (ValueError, TypeError):
            limit = 200
        with self.lock:
            rows = self.db.execute(
                "SELECT id, conversation_id, group_name, requested_at, returned, "
                "added, status, note FROM poll_log "
                "ORDER BY requested_at DESC, id DESC LIMIT ?", (limit,)
            ).fetchall()
        cols = ("id", "conversation_id", "group_name", "requested_at",
                "returned", "added", "status", "note")
        return [dict(zip(cols, r)) for r in rows]

    def delete_logs(self, kind, ids=None, all_rows=False):
        """Delete individual, selected, or all execution / chat-request logs."""
        table = {"save": "save_log", "poll": "poll_log"}.get(kind)
        if not table:
            raise ValueError("kind 必须是 save 或 poll")
        with self.lock:
            if all_rows:
                cur = self.db.execute(f"DELETE FROM {table}")
            else:
                clean = []
                for i in ids or []:
                    try:
                        clean.append(int(i))
                    except (ValueError, TypeError):
                        continue
                if not clean:
                    return 0
                marks = ",".join("?" for _ in clean)
                cur = self.db.execute(f"DELETE FROM {table} WHERE id IN ({marks})", clean)
            self.db.commit()
            return cur.rowcount

    def reset_state(self, scope):
        """Reset dedupe/status and/or logs without touching config or messages."""
        if scope not in ("records", "task_stats", "save_logs", "poll_logs", "all"):
            raise ValueError("scope 不合法")
        removed = {"records": 0, "save_logs": 0, "poll_logs": 0}
        with self.lock:
            if scope in ("records", "all"):
                removed["records"] = self.db.execute("DELETE FROM save_record").rowcount
            if scope in ("save_logs", "all"):
                removed["save_logs"] = self.db.execute("DELETE FROM save_log").rowcount
            if scope in ("poll_logs", "all"):
                removed["poll_logs"] = self.db.execute("DELETE FROM poll_log").rowcount
            if scope in ("task_stats", "records", "all"):
                self.status["tasks"] = {}
            self.db.commit()
        return removed

    def unify_task_names(self, task_id, dry_run=False, fingerprint=""):
        """Preview or execute unified renaming for a task's save folder.

        dry_run=True computes the plan only (old → new names, duplicate files to
        delete) without touching the drive. Executing requires the fingerprint
        from the preview so a changed folder is never modified blindly.
        """
        if not self.task_lock.acquire(blocking=False):
            return {"ok": False, "reason": "已有任务在执行中，请稍后再试"}
        try:
            cfg = self.get_config()
            if not cfg["cookie"]:
                return {"ok": False, "reason": "尚未配置 Cookie"}
            task = next((t for t in cfg["tasks"] if t["id"] == str(task_id or "")), None)
            if not task:
                return {"ok": False, "reason": "任务不存在"}
            try:
                res = unify_names(DriveClient(cfg["cookie"]), task,
                                  apply=not dry_run,
                                  fingerprint=str(fingerprint or "") or None)
            except AuthExpiredError as e:
                with self.lock:
                    self.status["cookie_ok"] = False
                    self.status["cookie_error"] = str(e)
                return {"ok": False, "reason": str(e)}
            except SaveError as e:
                return {"ok": False, "reason": str(e)}
            with self.lock:
                if not self.status["cookie_ok"] and cfg["cookie"]:
                    self.status["cookie_ok"] = True
                    self.status["cookie_error"] = ""
            res["ok"] = True
            res["reason"] = ""
            return res
        finally:
            self.task_lock.release()

    def run_tasks(self, only_urls=None):
        """Check all enabled auto-save tasks against candidate resources.

        only_urls=None (manual run): scan all resources currently in the DB.
        only_urls=set/list (automatic run after a chat poll): restrict to the
        share links extracted from the newly arrived messages only, so old
        expired shares are not re-checked on every scheduled poll.
        Already-recorded links are skipped so the same share is never processed
        twice for the same task.
        """
        if not self.task_lock.acquire(blocking=False):
            return {"ok": False, "reason": "已有任务检查在执行中", "processed": 0}
        try:
            cfg = self.get_config()
            tasks = [t for t in cfg["tasks"] if t.get("enabled")]
            if not cfg["cookie"]:
                return {"ok": False, "reason": "尚未配置 Cookie", "processed": 0}
            if not tasks:
                return {"ok": True, "reason": "", "processed": 0}
            auto_mode = only_urls is not None
            allowed = set(only_urls) if auto_mode else None
            resources = self.list_resources(keywords="", limit=5000)
            if auto_mode:
                resources = [r for r in resources if r["url"] in allowed]
            client = None
            processed = 0
            for t in tasks:
                tid = t["id"]
                try:
                    # 任务名称始终作为匹配关键字之一；填写的关键字与其结合（任一命中）
                    kw_text = "\n".join(x for x in (t.get("name", ""), t.get("keywords", "")) if x)
                    pats = compile_keywords(kw_text)
                    matched = [r for r in resources if match_keywords(r["name"], pats)]
                    with self.lock:
                        done = {r[0] for r in self.db.execute(
                            "SELECT url FROM save_record WHERE task_id=?", (tid,)
                        )}
                    fresh = [r for r in matched if r["url"] not in done]
                    # 单轮上限，避免风控；剩余下轮继续。匹配到多个链接时逐个检查，
                    # 单个链接失效不应影响同任务其它链接与其它任务。
                    fresh = fresh[:20]
                    task_stat = {"last_run": time.strftime("%Y-%m-%d %H:%M:%S"),
                                 "mode": "auto" if auto_mode else "manual",
                                 "resources": len(resources), "matched": len(matched),
                                 "done": len(done), "fresh": len(fresh),
                                 "saved": 0, "skipped": 0, "failed": 0, "note": ""}
                    if not matched:
                        if auto_mode:
                            task_stat["note"] = "本次新消息中无匹配该任务的资源链接"
                        else:
                            # 给出可自查的提示，避免「处理 0 个资源」无从下手
                            task_stat["note"] = (
                                f"资源库 {len(resources)} 条中未匹配到含「{t.get('name', '')}"
                                + (f"」或「{t.get('keywords', '')}" if t.get("keywords") else "")
                                + "」的资源，请确认已拉取相关群消息且资源名包含该关键字"
                            )
                    elif not fresh:
                        task_stat["note"] = (
                            f"匹配到 {len(matched)} 条，但都已处理过（去重记录），无新增可转存资源"
                        )
                    notes = []
                    for r in fresh:
                        # 「仅转存最新编号」：一旦某链接成功保存了新资源，就无需再试更旧的链接；
                        # 但若该链接失败（如失效 404），仍继续尝试后续匹配的链接。
                        if t.get("latest_only") and task_stat["saved"] > 0:
                            break
                        saved_files, n_saved, n_skipped, n_renamed = [], 0, 0, 0
                        try:
                            if client is None:
                                client = DriveClient(cfg["cookie"])
                            res = save_resource(client, t, r)
                            saved_files = res.get("saved_files", [])
                            n_saved, n_skipped, n_renamed = res["saved"], res["skipped"], res["renamed"]
                            if res["errors"]:
                                status = "failed"
                            elif res["saved"]:
                                status = "ok"
                            else:
                                status = "skipped"
                            detail = res["note"] or (
                                f"转存 {res['saved']} / 跳过 {res['skipped']} / 重命名 {res['renamed']}"
                            )
                            task_stat[{"ok": "saved", "skipped": "skipped", "failed": "failed"}[status]] += 1
                            processed += 1
                            if status == "failed":
                                notes.append(detail)
                        except AuthExpiredError as e:
                            # 确认登录态失效：顶栏 Cookie 状态同步标红，并中止本轮
                            status, detail = "failed", str(e)
                            task_stat["failed"] += 1
                            notes.append(detail)
                            with self.lock:
                                self.db.execute(
                                    "INSERT INTO save_log (task_id, task_name, url, resource_name, "
                                    "status, files, saved, skipped, renamed, note, saved_at) "
                                    "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                                    (tid, t.get("name", ""), r["url"], r.get("name", ""),
                                     status, "[]", 0, 0, 0, detail, int(time.time())),
                                )
                                self.db.commit()
                                self.status["tasks"][tid] = task_stat
                                self.status["cookie_ok"] = False
                                self.status["cookie_error"] = detail
                            return {"ok": False, "reason": detail, "processed": processed}
                        except SaveError as e:
                            # 普通接口错误（如 403/404/超时，多为链接失效或风控）：只记该条失败并继续
                            status, detail = "failed", str(e)
                            task_stat["failed"] += 1
                            notes.append(detail)
                        with self.lock:
                            # 只有成功或正常跳过才写入去重表；失败不锁死，允许下一轮重试
                            if status in ("ok", "skipped"):
                                self.db.execute(
                                    "INSERT OR REPLACE INTO save_record VALUES (?,?,?,?,?)",
                                    (tid, r["url"], status, detail, int(time.time())),
                                )
                            self.db.execute(
                                "INSERT INTO save_log (task_id, task_name, url, resource_name, "
                                "status, files, saved, skipped, renamed, note, saved_at) "
                                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                                (tid, t.get("name", ""), r["url"], r.get("name", ""),
                                 status, json.dumps(saved_files, ensure_ascii=False),
                                 n_saved, n_skipped, n_renamed, detail, int(time.time())),
                            )
                            self.db.commit()
                    if notes:
                        task_stat["note"] = "；".join(notes[:3])
                    with self.lock:
                        self.status["tasks"][tid] = task_stat
                except Exception as e:
                    with self.lock:
                        self.status["tasks"][tid] = {
                            "last_run": time.strftime("%Y-%m-%d %H:%M:%S"),
                            "note": str(e), "saved": 0, "skipped": 0, "failed": 0,
                        }
                    print(f"task {tid} failed: {e}", file=sys.stderr, flush=True)
            return {"ok": True, "reason": "", "processed": processed}
        finally:
            self.task_lock.release()

    def poll_loop(self):
        """仅在设定的日期与时间点请求全部群，其余时间不请求。"""
        while self.status["running"]:
            cfg = self.get_config()
            now_mono = time.monotonic()
            # 每小时至少清理一次过期消息（配置变更时也会立即清理）
            if now_mono - self.last_cleanup >= 3600:
                self.last_cleanup = now_mono
                try:
                    self.cleanup_old_messages()
                except Exception as e:
                    print(f"cleanup failed: {e}", file=sys.stderr, flush=True)
            now_ts = time.time()
            with self.lock:
                trigger = self.next_trigger
                if not trigger:
                    trigger = self.next_trigger = next_scheduled_ts(cfg["schedule"], now_ts) or 0.0
                fired = bool(trigger and now_ts >= trigger)
                if fired:
                    # 先推进到下一次触发点，避免同一时间点重复触发
                    self.next_trigger = next_scheduled_ts(cfg["schedule"], now_ts) or 0.0
            if fired:
                try:
                    self.poll_group()
                except Exception as e:
                    print(f"poll loop error: {e}", file=sys.stderr, flush=True)
                continue
            with self.lock:
                trigger = self.next_trigger
            wait = max(0.1, min(trigger - time.time(), 3600)) if trigger else 60
            if self.wake.wait(timeout=wait):
                self.wake.clear()

    def poll_group(self, only=None, sync_tasks=False):
        """Poll given groups (or all); abort the round on cookie auth failure.
        Returns a short summary for manual refresh.
        """
        with self.poll_lock:
            res = self._poll_group(only)
        # fresh_urls 仅供内部触发任务使用，不可出现在 HTTP JSON 响应中
        fresh_urls = res.pop("fresh_urls", None) or set()
        if fresh_urls:
            # 自动触发的转存：只检查本次新消息里的分享链接，避免反复检查
            # 历史消息中已过期的链接；手动执行任务（/api/tasks/run）仍全库检查。
            if sync_tasks:
                try:
                    res["tasks"] = self.run_tasks(only_urls=fresh_urls)
                except Exception as e:
                    print(f"run_tasks failed: {e}", file=sys.stderr, flush=True)
            else:
                threading.Thread(
                    target=self.run_tasks, kwargs={"only_urls": fresh_urls}, daemon=True
                ).start()
                res["tasks"] = "后台检查中"
        return res

    def _update_size(self, gid, base_size, used_size, expanded, gap, overlap_ratio):
        """Adapt per-group fetch size: remember enlarged size, shrink back when idle."""
        st = self.adapt.get(gid)
        if st is None:
            return
        st["last_overlap"] = None if overlap_ratio is None else round(overlap_ratio, 3)
        st["gap"] = gap
        if gap:
            st["gap_count"] += 1
            st["note"] = "检测到消息窗口缺口，已扩大请求条数至上限仍无法补回"
        elif expanded:
            st["note"] = f"检测到消息缺口，已自动扩大请求条数至 {used_size} 条补回"
        else:
            st["note"] = ""
        if expanded or gap:
            st["cur_size"] = used_size
            st["size_idle_streak"] = 0
        elif (used_size > base_size and overlap_ratio is not None
              and overlap_ratio >= ADAPT_IDLE_THRESHOLD):
            st["size_idle_streak"] = st.get("size_idle_streak", 0) + 1
            if st["size_idle_streak"] >= ADAPT_MIN_HITS:
                st["cur_size"] = max(base_size, int(used_size * ADAPT_SHRINK))
                st["size_idle_streak"] = 0
        else:
            st["size_idle_streak"] = 0
        st["last_size"] = used_size

    def _poll_group(self, only=None):
        cfg = self.get_config()
        if not cfg["cookie"] or not cfg["groups"]:
            return {"ok": False, "reason": "尚未配置 Cookie 或群聊 ID", "added": 0}
        groups = [g for g in cfg["groups"] if only is None or g["id"] in only]
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        cutoff = int(time.time() * 1000) - cfg["retention_days"] * 86400 * 1000
        auth_failed = False
        total_added = 0
        all_fresh_urls = set()
        for g in groups:
            req_ts = int(time.time())
            with self.lock:
                st = self.adapt.setdefault(g["id"], self.default_adapt(cfg["fetch_size"]))
                prev_max = self.db.execute(
                    "SELECT MAX(msg_seq) FROM message WHERE conversation_id=?", (g["id"],)
                ).fetchone()[0]
            try:
                # 上次最大序号已掉出窗口 → 有消息丢失，自动翻倍扩大请求条数补回
                raw_msgs, used_size, expanded = fetch_with_gap_fill(
                    cfg["cookie"], g["id"], g["type"], st["cur_size"], prev_max
                )
                # 保留天数之外的消息不入库，只有有效期内的资源写入数据库
                msgs = [m for m in raw_msgs if m.get("msg_time", 0) >= cutoff]
                expired = len(raw_msgs) - len(msgs)
                with self.lock:
                    known = {r[0] for r in self.db.execute(
                        "SELECT msg_seq FROM message WHERE conversation_id=?", (g["id"],)
                    )}
                    added = 0
                    fresh_contents = []
                    for m in msgs:
                        # 超期已在上面过滤；库中已存在的序号直接跳过，不重复入库
                        if m["msg_seq"] in known:
                            continue
                        self.db.execute(
                            "INSERT OR IGNORE INTO message VALUES (?,?,?,?,?,?)",
                            (m["conversation_id"], m["msg_seq"], m["msg_time"],
                             m["content"], m["sender"], m["msg_type"]),
                        )
                        known.add(m["msg_seq"])
                        added += 1
                        fresh_contents.append(m["content"])
                    self.db.commit()
                for content in fresh_contents:
                    for _name, url in extract_resources(content):
                        all_fresh_urls.add(url)
                # 重叠度 = 本次返回中「上次已见过」的比例；
                # 缺口 = 扩大条数到上限后，上次最大序号仍不在窗口内且本次全是新消息
                # 首次拉取（无历史）不做自适应判断：窗口满只说明历史积累，不代表繁忙
                overlap_ratio = None
                gap = False
                if raw_msgs and prev_max is not None:
                    seen = sum(1 for m in raw_msgs if m["msg_seq"] in known)
                    overlap_ratio = seen / len(raw_msgs)
                    returned_seqs = {m["msg_seq"] for m in raw_msgs}
                    if prev_max not in returned_seqs and msgs and added == len(msgs):
                        gap = True
                with self.lock:
                    self._update_size(g["id"], cfg["fetch_size"], used_size, expanded, gap, overlap_ratio)
                    st = self.adapt[g["id"]]
                total_added += added
                entry = {
                    "id": g["id"], "name": g["name"],
                    "overlap": st["last_overlap"],
                    "gap": gap, "gap_count": st["gap_count"], "note": st["note"],
                    "last_ok": now, "last_error": "", "last_new": added, "last_count": len(raw_msgs),
                    "fetch_size": used_size, "size_expanded": expanded,
                }
                # 每次群聊请求都写记录（含无新增），便于确认刷新确实发起了请求
                note = f"超期未入库 {expired} 条" if expired else ""
                if expanded:
                    note = (note + "；" if note else "") + f"缺口已自动扩大请求至 {used_size} 条"
                self.add_poll_log(g["id"], g["name"], req_ts, len(raw_msgs), added, "ok", note)
            except AuthError as e:
                auth_failed = True
                entry = {"id": g["id"], "name": g["name"], "last_error": str(e),
                         "last_new": 0, "last_count": 0}
                self.add_poll_log(g["id"], g["name"], req_ts, 0, 0, "error", str(e))
            except Exception as e:
                entry = {"id": g["id"], "name": g["name"], "last_error": str(e),
                         "last_new": 0, "last_count": 0}
                self.add_poll_log(g["id"], g["name"], req_ts, 0, 0, "error", str(e))
                print(f"poll group {g['id']} failed: {e}", file=sys.stderr, flush=True)
            with self.lock:
                self.status["groups"][g["id"]] = entry
                if auth_failed:
                    self.status["cookie_ok"] = False
                    self.status["cookie_error"] = entry["last_error"]
                else:
                    # 群聊接口是同一登录态：既然拉取成功，说明 Cookie 有效，
                    # 同步恢复顶栏状态（避免任务侧偶发 401 标红后顶栏一直显示失效）
                    if not self.status["cookie_ok"] and cfg["cookie"]:
                        self.status["cookie_ok"] = True
                        self.status["cookie_error"] = ""
                    self.status["last_poll"] = now
            if auth_failed:
                return {"ok": False, "reason": entry["last_error"], "added": 0}
        return {"ok": True, "reason": "", "added": total_added, "fresh_urls": all_fresh_urls}


def peercred_uid(conn):
    """Kernel-verified UID of the Unix socket peer (SO_PEERCRED), or None."""
    if not hasattr(socket, "SO_PEERCRED"):
        return None
    try:
        size = struct.calcsize("3i")  # struct ucred: pid, uid, gid
        return struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET,
                                                   socket.SO_PEERCRED, size))[1]
    except OSError:
        return None


def trusted_peer_uids():
    """UIDs permitted to talk to the gateway Unix socket.

    The fnOS unified gateway connects as www-data; root and the app's own
    service account are also allowed. Extra UIDs or usernames can be added via
    QUARKGROUPSAVE_TRUSTED_UIDS (comma-separated).
    """
    uids = {0, os.geteuid()}
    try:
        uids.add(pwd.getpwnam("www-data").pw_uid)
    except KeyError:
        pass
    for item in os.environ.get("QUARKGROUPSAVE_TRUSTED_UIDS", "").split(","):
        item = item.strip()
        if not item:
            continue
        if item.isdigit():
            uids.add(int(item))
        else:
            try:
                uids.add(pwd.getpwnam(item).pw_uid)
            except KeyError:
                pass
    return uids


def make_handler(app):
    class Handler(BaseHTTPRequestHandler):
        server_version = "QuarkGroupSave/" + VERSION

        def setup(self):
            super().setup()
            # 每个连接只查一次内核态对端 UID，无法由客户端伪造
            self._peer_uid = (peercred_uid(self.connection)
                              if getattr(self.server, "enforce_peercred", False) else None)

        def log_message(self, fmt, *args):
            sys.stderr.write("[http] " + (fmt % args) + "\n")

        def guard(self):
            """三层鉴权：来源校验 + 网关身份头校验；返回错误响应或 None。"""
            # 1) Socket 来源：仅网关服务账号 / 应用自身 / root 可连
            if getattr(self.server, "enforce_peercred", False):
                if self._peer_uid is None or self._peer_uid not in self.server.trusted_uids:
                    return self.send(403, {"error": "来源不受信任，请通过飞牛统一网关访问"})
            p = self.route()
            if p == "/healthz":
                return None
            # 2) 身份头只在 Unix socket 网关链路上可信；TCP 监听一律不信任
            if not getattr(self.server, "trust_gateway", False):
                return self.send(403, {"error": "仅允许通过飞牛统一网关访问"})
            uid = (self.headers.get("X-Trim-Userid") or "").strip()
            is_admin = (self.headers.get("X-Trim-Isadmin") or "").strip().lower() == "true"
            if not uid or not is_admin:
                return self.send(403, {"error": "仅飞牛 NAS 管理员可访问夸克快存"})
            return None

        def route(self):
            p = self.path.split("?", 1)[0]
            if p == PREFIX:
                return "/"
            if p.startswith(PREFIX + "/"):
                return p[len(PREFIX):]
            return p

        def query(self):
            from urllib.parse import urlparse, parse_qs
            return parse_qs(urlparse(self.path).query)

        def send(self, code, body, ctype="application/json; charset=utf-8"):
            if isinstance(body, (dict, list)):
                body = json.dumps(body, ensure_ascii=False).encode("utf-8")
            elif isinstance(body, str):
                body = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def serve_ui(self, rel):
            """静态资源（仅 ui/ 目录下的 css/js/svg，白名单后缀 + 路径穿越防护）。"""
            rel = (rel or "").split("?", 1)[0]
            if not rel or "\\" in rel or ".." in rel.split("/"):
                return self.send(404, {"error": "not found"})
            ctype = {
                ".css": "text/css; charset=utf-8",
                ".js": "application/javascript; charset=utf-8",
                ".svg": "image/svg+xml",
                ".html": "text/html; charset=utf-8",
            }.get(Path(rel).suffix.lower())
            if not ctype:
                return self.send(404, {"error": "not found"})
            try:
                base = UI_DIR.resolve()
                fp = (base / rel).resolve()
                if base not in fp.parents or not fp.is_file():
                    return self.send(404, {"error": "not found"})
                body = fp.read_bytes()
            except OSError:
                return self.send(404, {"error": "not found"})
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(body)
            return None

        def do_GET(self):
            denied = self.guard()
            if denied is not None:
                return denied
            p = self.route()
            if p == "/" or p == "/index.html":
                return self.send(200, app.html, "text/html; charset=utf-8")
            if p.startswith("/ui/"):
                return self.serve_ui(p[len("/ui/"):])
            if p == "/healthz":
                return self.send(200, {"ok": True})
            if p == "/api/config":
                return self.send(200, app.config_response())
            if p == "/api/account":
                return self.send(200, app.account_info())
            if p == "/api/account/avatar":
                blob = app.avatar_blob()
                if not blob:
                    return self.send(404, {"error": "头像不可用"})
                data, ctype = blob
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "private, max-age=300")
                self.end_headers()
                self.wfile.write(data)
                return None
            if p == "/api/config/export":
                data = app.export_backup()
                stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
                body = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Disposition",
                                 f'attachment; filename="quarkgroupsave-backup-{stamp}.json"')
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return None
            if p == "/api/status":
                return self.send(200, app.get_status())
            if p == "/api/messages":
                q = self.query()
                group = (q.get("group") or [""])[0]
                limit = (q.get("limit") or ["200"])[0]
                return self.send(200, {
                    "messages": app.list_messages(group, limit),
                    "status": app.get_status(),
                })
            if p == "/api/resources":
                q = self.query()
                group = (q.get("group") or [""])[0]
                limit = (q.get("limit") or ["500"])[0]
                try:
                    return self.send(200, {
                        "resources": app.list_resources(group, limit),
                        "status": app.get_status(),
                    })
                except ValueError as e:
                    return self.send(400, {"error": str(e)})
            if p == "/api/conversations":
                cookie = app.get_config()["cookie"]
                if not cookie:
                    return self.send(400, {"error": "先保存 Cookie 再获取群聊"})
                try:
                    return self.send(200, {"conversations": list_conversations(cookie)})
                except Exception as e:
                    return self.send(502, {"error": str(e)})
            if p == "/api/tasks":
                q = self.query()
                tid = (q.get("task_id") or [""])[0]
                return self.send(200, {
                    "tasks": app.get_config()["tasks"],
                    "status": app.get_status(),
                    "records": app.task_records(tid),
                    "logs": app.task_logs(tid),
                })
            if p == "/api/task-logs":
                q = self.query()
                tid = (q.get("task_id") or [""])[0]
                limit = (q.get("limit") or ["200"])[0]
                return self.send(200, {
                    "logs": app.task_logs(tid, limit),
                    "tasks": app.get_config()["tasks"],
                })
            if p == "/api/poll-logs":
                q = self.query()
                limit = (q.get("limit") or ["200"])[0]
                return self.send(200, {
                    "logs": app.poll_logs(limit),
                    "groups": app.get_config()["groups"],
                })
            if p == "/api/drive/folders":
                q = self.query()
                path = (q.get("path") or [""])[0]
                cookie = app.get_config()["cookie"]
                if not cookie:
                    return self.send(400, {"error": "先保存 Cookie 再浏览网盘目录"})
                try:
                    return self.send(200, {"folders": DriveClient(cookie).list_folders(path)})
                except SaveError as e:
                    return self.send(400, {"error": str(e)})
                except Exception as e:
                    return self.send(502, {"error": str(e)})
            return self.send(404, {"error": "not found"})

        def do_POST(self):
            denied = self.guard()
            if denied is not None:
                return denied
            p = self.route()
            if p == "/api/refresh":
                # 同步只做群聊拉取入库；自动转存放后台，避免耗时过长触发网关超时
                result = app.poll_group()
                result["status"] = app.get_status()
                return self.send(200, result)
            if p == "/api/tasks/run":
                result = app.run_tasks()
                result["status"] = app.get_status()
                return self.send(200, result)
            if p == "/api/tasks/unify":
                length = int(self.headers.get("Content-Length", "0"))
                if length > (1 << 20):
                    return self.send(413, {"error": "body too large"})
                try:
                    req = json.loads(self.rfile.read(length) or b"{}")
                except ValueError:
                    return self.send(400, {"error": "invalid json"})
                result = app.unify_task_names(
                    str(req.get("task_id") or ""),
                    dry_run=bool(req.get("dry_run", False)),
                    fingerprint=str(req.get("fingerprint") or ""),
                )
                result["status"] = app.get_status()
                return self.send(200, result)
            if p == "/api/tasks/reset":
                length = int(self.headers.get("Content-Length", "0"))
                if length > (1 << 20):
                    return self.send(413, {"error": "body too large"})
                try:
                    req = json.loads(self.rfile.read(length) or b"{}")
                except ValueError:
                    return self.send(400, {"error": "invalid json"})
                tid = str(req.get("task_id") or "")
                removed = app.reset_task_records(tid)
                return self.send(200, {"ok": True, "removed": removed})
            if p == "/api/logs/delete":
                length = int(self.headers.get("Content-Length", "0"))
                if length > (1 << 20):
                    return self.send(413, {"error": "body too large"})
                try:
                    req = json.loads(self.rfile.read(length) or b"{}")
                except ValueError:
                    return self.send(400, {"error": "invalid json"})
                ids = req.get("ids") or []
                if not isinstance(ids, list):
                    return self.send(400, {"error": "ids 必须是数组"})
                try:
                    removed = app.delete_logs(
                        str(req.get("kind") or ""), ids, bool(req.get("all"))
                    )
                except ValueError as e:
                    return self.send(400, {"error": str(e)})
                return self.send(200, {"ok": True, "removed": removed})
            if p == "/api/state/reset":
                length = int(self.headers.get("Content-Length", "0"))
                if length > (1 << 20):
                    return self.send(413, {"error": "body too large"})
                try:
                    req = json.loads(self.rfile.read(length) or b"{}")
                except ValueError:
                    return self.send(400, {"error": "invalid json"})
                try:
                    removed = app.reset_state(str(req.get("scope") or ""))
                except ValueError as e:
                    return self.send(400, {"error": str(e)})
                return self.send(200, {
                    "ok": True, "removed": removed, "status": app.get_status(),
                })
            if p == "/api/messages/cleanup":
                length = int(self.headers.get("Content-Length", "0"))
                if length > (1 << 20):
                    return self.send(413, {"error": "body too large"})
                try:
                    req = json.loads(self.rfile.read(length) or b"{}")
                except ValueError:
                    return self.send(400, {"error": "invalid json"})
                try:
                    days = int(req.get("days"))
                except (TypeError, ValueError):
                    return self.send(400, {"error": "days 必须是整数"})
                try:
                    removed = app.cleanup_messages(days)
                except ValueError as e:
                    return self.send(400, {"error": str(e)})
                return self.send(200, {
                    "ok": True, "removed": removed, "status": app.get_status(),
                })
            if p == "/api/drive/folders":
                length = int(self.headers.get("Content-Length", "0"))
                if length > (1 << 20):
                    return self.send(413, {"error": "body too large"})
                try:
                    req = json.loads(self.rfile.read(length) or b"{}")
                except ValueError:
                    return self.send(400, {"error": "invalid json"})
                cookie = app.get_config()["cookie"]
                if not cookie:
                    return self.send(400, {"error": "先保存 Cookie 再创建网盘目录"})
                try:
                    res = DriveClient(cookie).create_folder(
                        req.get("parent", ""), req.get("name", "")
                    )
                except SaveError as e:
                    return self.send(400, {"error": str(e)})
                except Exception as e:
                    return self.send(502, {"error": str(e)})
                return self.send(200, {"ok": True, "folder": res})
            if p == "/api/tasks":
                length = int(self.headers.get("Content-Length", "0"))
                if length > (1 << 20):
                    return self.send(413, {"error": "body too large"})
                try:
                    req = json.loads(self.rfile.read(length) or b"{}")
                except ValueError:
                    return self.send(400, {"error": "invalid json"})
                if not isinstance(req.get("tasks"), list):
                    return self.send(400, {"error": "tasks 必须是数组"})
                cur = app.get_config()
                nxt = dict(cur)
                nxt["tasks"] = req["tasks"]
                try:
                    saved = app.save_config(nxt)
                except ValueError as e:
                    return self.send(400, {"error": str(e)})
                return self.send(200, {"ok": True, "tasks": saved["tasks"]})
            if p == "/api/config/import":
                length = int(self.headers.get("Content-Length", "0"))
                if length > (32 << 20):
                    return self.send(413, {"error": "备份文件过大（上限 32MB）"})
                try:
                    req = json.loads(self.rfile.read(length) or b"{}")
                except ValueError:
                    return self.send(400, {"error": "invalid json"})
                try:
                    result = app.import_backup(req, replace=bool(req.get("replace")))
                except ValueError as e:
                    return self.send(400, {"error": str(e)})
                return self.send(200, result)
            if p == "/api/config":
                length = int(self.headers.get("Content-Length", "0"))
                if length > (1 << 20):
                    return self.send(413, {"error": "body too large"})
                try:
                    req = json.loads(self.rfile.read(length) or b"{}")
                except ValueError as e:
                    return self.send(400, {"error": "invalid json"})
                cur = app.get_config()
                nxt = default_config()
                # 支持部分更新：未传的字段保持当前值（例如只更新 Cookie 后去获取群聊）
                if isinstance(req.get("groups"), list):
                    nxt["groups"] = req["groups"]
                else:
                    nxt["groups"] = cur["groups"]
                nxt["schedule"] = req["schedule"] if "schedule" in req else cur["schedule"]
                nxt["fetch_size"] = req.get("fetch_size") or cur["fetch_size"] or 50
                nxt["retention_days"] = req.get("retention_days") or cur["retention_days"] or DEFAULT_RETENTION_DAYS
                nxt["keywords"] = req["keywords"] if isinstance(req.get("keywords"), str) else cur["keywords"]
                cookie_in = clean_cookie(req.get("cookie"))
                # 填了新 Cookie 就用新的；留空才保持已保存的 Cookie
                nxt["cookie"] = cookie_in or cur["cookie"]
                nxt["tasks"] = req["tasks"] if isinstance(req.get("tasks"), list) else cur["tasks"]
                nxt["save_roots"] = (req["save_roots"] if isinstance(req.get("save_roots"), list)
                                     else cur.get("save_roots", [DEFAULT_SAVE_ROOT]))
                try:
                    saved = app.save_config(nxt)
                except ValueError as e:
                    return self.send(400, {"error": str(e)})
                return self.send(200, {"ok": True, "groups": len(saved["groups"]),
                                       "save_roots": saved["save_roots"]})
            return self.send(404, {"error": "not found"})

    return Handler


class UnixHTTPServer(ThreadingHTTPServer):
    address_family = socket.AF_UNIX
    daemon_threads = True
    trust_gateway = True
    enforce_peercred = hasattr(socket, "SO_PEERCRED")

    def __init__(self, *args, **kwargs):
        self.trusted_uids = trusted_peer_uids()
        super().__init__(*args, **kwargs)

    def server_bind(self):
        super().server_bind()
        # 默认仅所有者可连；网关 www-data 的访问权限由 cmd/main 精确授予（ACL / 组），
        # 不再开放 0666，避免本机普通用户绕过网关直连 socket
        os.chmod(self.server_address, 0o600)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--socket", default=os.environ.get("QUARKGROUPSAVE_SOCKET", ""))
    ap.add_argument("--listen", default=os.environ.get("QUARKGROUPSAVE_LISTEN", ""))
    ap.add_argument("--allow-tcp", action="store_true",
                    help="显式允许 TCP 监听（默认禁用；TCP 不信任网关身份头，所有请求返回 403）")
    ap.add_argument("--data", default=os.environ.get(
        "QUARKGROUPSAVE_DATA_DIR",
        os.path.join(os.environ.get("TRIM_PKGVAR", ""), "data") or "./data",
    ))
    ap.add_argument("--version", action="store_true")
    args = ap.parse_args()

    if args.version:
        print("quarkgroupsave", VERSION)
        return
    if args.listen and not args.allow_tcp:
        print("TCP 监听默认禁用（已忽略 --listen=%s）；如需启用请显式加 --allow-tcp，"
              "该监听不信任网关身份头，所有请求将返回 403" % args.listen, flush=True)
        args.listen = ""
    if not args.socket and not args.listen:
        appdest = os.environ.get("TRIM_APPDEST", "/tmp")
        args.socket = os.path.join(appdest, "quarkgroupsave.sock")

    app = App(args.data)
    threading.Thread(target=app.poll_loop, daemon=True).start()
    handler = make_handler(app)
    servers = []

    if args.socket:
        Path(args.socket).parent.mkdir(parents=True, exist_ok=True)
        try:
            os.unlink(args.socket)
        except FileNotFoundError:
            pass
        srv = UnixHTTPServer(args.socket, handler)
        servers.append(srv)
        print(f"listening on unix {args.socket}", flush=True)
    if args.listen:
        host, port = args.listen.rsplit(":", 1)
        srv = ThreadingHTTPServer((host, int(port)), handler)
        srv.daemon_threads = True
        srv.trust_gateway = False  # TCP 不经过网关，一律不信任 X-Trim-* 身份头
        servers.append(srv)
        print(f"listening on tcp {args.listen} (不信任网关身份头，仅作受限调试)", flush=True)

    def shutdown(signum, frame):
        app.status["running"] = False
        app.wake.set()
        for s in servers:
            threading.Thread(target=s.shutdown, daemon=True).start()
        sys.exit(0)

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    try:
        servers[0].serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if args.socket:
            try:
                os.unlink(args.socket)
            except FileNotFoundError:
                pass


if __name__ == "__main__":
    main()
