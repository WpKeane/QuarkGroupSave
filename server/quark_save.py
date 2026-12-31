#!/usr/bin/env python3
"""Quark share-link auto-save for QuarkGroupSave (fnOS native app).

Reuses the QuarkGroupSave login Cookie to transfer a shared link's files into a
folder of the user's own Quark Drive, optionally renaming files with a regex
template plus placeholder tokens ({TASKNAME}, {SEASON}, {EPISODE}, {EXT}, ...).

Design notes:
- Python 3 standard library only, no third-party dependencies.
- API protocol, rename template engine and filename parsing in this module are
  original implementations written for QuarkGroupSave; request endpoints and
  parameter names follow the public Quark web client interface.
- Read-only against the chat API; only drive-pc.quark.cn is used for transfers.
"""
import hashlib
import json
import os
import random
import re
import time
import urllib.error
import urllib.parse
import urllib.request

DRIVE_HOST = "https://drive-pc.quark.cn"
ORIGIN = "https://pan.quark.cn"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36 "
    "QuarkGroupSave/1.0.0"
)


def _request_nonce():
    """Randomized millisecond value sent as __dt (kept in the 1–5 minute range)."""
    return random.randrange(60000, 300000)

_LINK_KEY_RE = re.compile(r"[?&]pwd=([0-9A-Za-z]+)", re.I)

MAX_BATCH = 100          # sharepage/save 每批最多 100 个文件
TASK_MAX_POLL = 80       # 轮询任务状态最多次数
TASK_POLL_INTERVAL = 0.5
DIR_CACHE_TTL = 300      # 目录 fid 缓存秒数
DEFAULT_SAVE_ROOT = "/来自：分享"   # 默认转存主目录


def norm_dir(path):
    """Normalize a Quark drive folder path to '/a/b' (no trailing slash)."""
    s = str(path or "").strip().replace("\\", "/")
    s = re.sub(r"/+", "/", s)
    if not s.startswith("/"):
        s = "/" + s
    return s.rstrip("/") or "/"


def join_save_path(base_dir, task_name):
    """Final save folder = base_dir / task_name (task name stays one safe level)."""
    base = norm_dir(base_dir)
    if base == "/":
        base = DEFAULT_SAVE_ROOT
    leaf = str(task_name or "").strip().replace("\\", "/").strip("/")
    leaf = re.sub(r"/+", "_", leaf).strip() or "未命名"
    return norm_dir(base + "/" + leaf)


def task_savepath(task):
    """Effective save folder for a task: base_dir + name, or legacy savepath."""
    base = str(task.get("base_dir") or "").strip()
    name = str(task.get("name") or "").strip()
    if base and name:
        return join_save_path(base, name)
    return norm_dir(task.get("savepath") or "")

# 任务类型 -> 常见扩展名（小写，含点）；不选类型表示不限制
FILE_TYPES = {
    "video": {
        ".mp4", ".mkv", ".avi", ".mov", ".rmvb", ".rm", ".wmv", ".flv",
        ".ts", ".m2ts", ".mts", ".webm", ".mpg", ".mpeg", ".3gp", ".vob",
        ".ogm", ".ogv", ".asf", ".divx", ".f4v", ".m4v", ".m3u8",
        ".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx",  # 常见配套字幕
    },
    "audio": {
        ".mp3", ".flac", ".wav", ".aac", ".m4a", ".ogg", ".wma", ".ape",
        ".opus", ".alac", ".aiff", ".amr", ".ac3", ".dts", ".dsf", ".dff",
    },
    "image": {
        ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tif", ".tiff",
        ".heic", ".svg", ".ico", ".raw", ".cr2", ".nef", ".arw",
    },
    "doc": {
        ".txt", ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
        ".epub", ".mobi", ".azw3", ".md", ".rtf", ".csv", ".wps", ".odt",
        ".ods", ".odp", ".chm", ".fb2", ".djvu", ".url", ".nfo",
    },
}


def allowed_extensions(file_types):
    """Return allowed lowercase extensions, or None when unrestricted."""
    exts = set()
    for ft in (file_types or []):
        exts.update(FILE_TYPES.get(ft, ()))
    return exts or None


class SaveError(Exception):
    pass


class AuthExpiredError(SaveError):
    """Confirmed login-state failure (HTTP 401 or explicit auth error code)."""


class DriveClient:
    """Minimal Quark Drive Web API client bound to one Cookie."""

    def __init__(self, cookie):
        self.cookie = (cookie or "").strip()
        if not self.cookie:
            raise SaveError("Cookie 未配置")
        self._dir_cache = {}  # path -> (fid, ts)

    def call(self, method, path, query=None, body=None):
        params = {"pr": "ucpro", "fr": "pc"}
        if query:
            params.update(query)
        url = f"{DRIVE_HOST}{path}?{urllib.parse.urlencode(params)}"
        headers = {
            "Cookie": self.cookie,
            "Origin": ORIGIN,
            "Referer": ORIGIN + "/",
            "Accept": "application/json",
            "User-Agent": UA,
        }
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"
            data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                raw = resp.read(16 << 20)
        except urllib.error.HTTPError as e:
            # 401/403 在此接口上常见于分享链接失效/无权限/风控，并非一定 Cookie 失效。
            # 只有能明确判定登录态失效（401 或响应体给出鉴权错误码）才报 Cookie 失效。
            body = ""
            try:
                body = e.read(4096).decode("utf-8", "ignore")
            except Exception:
                pass
            parsed_err = None
            try:
                parsed_err = json.loads(body)
            except ValueError:
                pass
            err_code = parsed_err.get("code") if isinstance(parsed_err, dict) else None
            err_msg = parsed_err.get("message") if isinstance(parsed_err, dict) else ""
            if err_code == 31001 or (e.code == 401 and (err_code in (401, 31001, None) or "登录" in err_msg or "cookie" in err_msg.lower())):
                raise AuthExpiredError(f"Cookie 已失效，请更新 Cookie（网盘接口 HTTP {e.code}）") from e
            detail = f"网盘接口 HTTP {e.code}"
            if err_code is not None:
                detail += f" code={err_code}"
            if err_msg:
                detail += f"：{err_msg}"
            raise SaveError(detail) from e
        except TimeoutError as e:
            raise SaveError("网盘接口请求超时") from e
        except urllib.error.URLError as e:
            raise SaveError(f"网盘接口请求失败：{e.reason}") from e
        try:
            parsed = json.loads(raw)
        except ValueError as e:
            raise SaveError("网盘接口响应不是合法 JSON") from e
        if parsed.get("code") != 0:
            if parsed.get("code") == 31001:
                raise AuthExpiredError("Cookie 已失效，请更新 Cookie")
            raise SaveError(f"网盘接口错误 code={parsed.get('code')}：{parsed.get('message')}")
        data = parsed.get("data")
        # 夸克分页总数在根级别 metadata._total，合并进 data 供 list_dir/list_share_files 使用
        if isinstance(data, dict) and isinstance(parsed.get("metadata"), dict):
            data = dict(data)
            data.setdefault("metadata", parsed["metadata"])
        return data or {}

    # --- 分享链接解析 ---
    @staticmethod
    def parse_share_url(url):
        """Return (pwd_id, passcode, pdir_fid, paths) for a Quark share URL.

        仅接受 pan.quark.cn 的 /s/<分享号> 链接；路径段若以 32 位字母数字
        fid 开头（可后接连字符与名称），视为链接里指向的具体条目；整段路径
        从深到浅排列，最后一节即当前所在目录。
        """
        raw = str(url or "")
        parts = urllib.parse.urlsplit(raw)
        if (parts.scheme.lower() not in ("http", "https")
                or parts.netloc.lower() != "pan.quark.cn"
                or not parts.path.startswith("/s/")):
            raise SaveError("不是有效的夸克分享链接")
        sid = parts.path[3:].split("/", 1)[0]
        if not (sid.isascii() and sid.isalnum()):
            raise SaveError("不是有效的夸克分享链接")
        key = _LINK_KEY_RE.search(raw)
        entries = []
        for chunk in raw.split("/"):
            if len(chunk) < 32:
                continue
            head = chunk[:32]
            if not (head.isascii() and head.isalnum()):
                continue
            label = chunk[32:]
            if label.startswith("-"):
                label = label[1:]
            entries.append({
                "fid": head,
                "name": urllib.parse.unquote(label).replace("*101", "-"),
            })
        current = entries[-1]["fid"] if entries else "0"
        return sid, (key.group(1) if key else ""), current, entries

    def get_stoken(self, pwd_id, passcode=""):
        d = self.call("POST", "/1/clouddrive/share/sharepage/token",
                      body={"pwd_id": pwd_id, "passcode": passcode})
        stoken = d.get("stoken")
        if not stoken:
            raise SaveError("获取分享 stoken 失败")
        return stoken

    def list_share_files(self, pwd_id, stoken, pdir_fid="0"):
        """List all files under a share link (paginated)."""
        out, page = [], 1
        while True:
            d = self.call("GET", "/1/clouddrive/share/sharepage/detail", query={
                "pwd_id": pwd_id, "stoken": stoken, "pdir_fid": pdir_fid,
                "force": "0", "_page": page, "_size": "50",
                "_fetch_banner": "0", "_fetch_share": "0", "_fetch_total": "1",
                "_sort": "file_type:asc,updated_at:desc", "ver": "2",
                "fetch_share_full_path": "0",
            })
            # 兼容 data 为 list 或 dict，字段名 list / file_list
            if isinstance(d, list):
                items = d
                meta = {}
            else:
                items = d.get("list") or d.get("file_list") or []
                meta = d.get("metadata") or {}
            out.extend(items)
            total = meta.get("_total") or (d.get("total") if isinstance(d, dict) else 0) \
                or (d.get("_total") if isinstance(d, dict) else 0) or 0
            if not items or len(out) >= int(total) or len(items) < 50:
                break
            page += 1
        return out

    # --- 目标目录 ---
    def path_list(self, paths):
        d = self.call("POST", "/1/clouddrive/file/info/path_list",
                      body={"file_path": paths[:50], "namespace": "0"})
        # 夸克该接口 data 直接是列表：[{file_path, fid}, ...]
        if isinstance(d, list):
            return d
        return d.get("files") or d.get("list") or []

    def mkdir(self, dir_path):
        d = self.call("POST", "/1/clouddrive/file", query={"uc_param_str": ""},
                      body={"pdir_fid": "0", "file_name": "", "dir_path": dir_path,
                            "dir_init_lock": False})
        return d.get("fid") if isinstance(d, dict) else None

    def ensure_dir(self, dir_path):
        """Resolve a drive path like '/备份/资料', creating missing folders."""
        path = (dir_path or "").strip().strip("/")
        if not path:
            return "0"
        parts = [p for p in path.split("/") if p]
        now = time.time()
        cached = self._dir_cache.get(path)
        if cached and now - cached[1] < DIR_CACHE_TTL:
            return cached[0]
        # 逐级解析，缺失的层级自动创建
        current = ""
        parent_fid = "0"
        for part in parts:
            current = current + "/" + part
            found = self.path_list([current])
            fid = None
            for item in found:
                if (item.get("file_path") or "").rstrip("/") == current.rstrip("/"):
                    fid = item.get("fid")
                    break
            if not fid and found and len(found) == 1:
                cand = found[0].get("fid")
                if cand and cand != "0":
                    fid = cand
            if not fid:
                fid = self.mkdir(current)
                if not fid:
                    raise SaveError(f"创建网盘目录失败：{current}")
            parent_fid = fid
        self._dir_cache[path] = (parent_fid, now)
        return parent_fid

    def list_dir(self, pdir_fid):
        """List files in an owned folder (paginated): [{fid, file_name, dir}]."""
        out, page = [], 1
        while True:
            d = self.call("GET", "/1/clouddrive/file/sort", query={
                "uc_param_str": "", "pdir_fid": pdir_fid, "_page": page, "_size": "50",
                "_fetch_total": "1", "_fetch_sub_dirs": "0",
                "_sort": "file_type:asc,updated_at:desc",
                "_fetch_full_path": "0", "fetch_all_file": "1",
                "fetch_risk_file_name": "1",
            })
            items = d.get("list") or d.get("file_list") or []
            out.extend(items)
            meta = d.get("metadata") or {}
            total = meta.get("_total") or d.get("total") or d.get("_total") or 0
            if not items or (total and len(out) >= int(total)) or len(items) < 50:
                break
            page += 1
        return out

    def resolve_dir(self, dir_path):
        """Return (fid, exists) for a drive path without creating anything."""
        path = (dir_path or "").strip().strip("/")
        if not path:
            return "0", True
        target = "/" + path
        found = self.path_list([target])
        for item in found:
            if (item.get("file_path") or "").rstrip("/") == target:
                return item.get("fid"), True
        if found and len(found) == 1:
            cand = found[0].get("fid")
            if cand and cand != "0":
                return cand, True
        return "0", False

    def list_folders(self, dir_path=""):
        """List direct child folders of dir_path: [{fid, name, path}]."""
        path = (dir_path or "").strip().strip("/")
        fid, exists = self.resolve_dir(path)
        if not exists:
            return []
        prefix = ("/" + path) if path else ""
        out = []
        for it in self.list_dir(fid):
            if it.get("dir"):
                name = it.get("file_name", "")
                out.append({"fid": it.get("fid"), "name": name,
                            "path": prefix + "/" + name})
        return sorted(out, key=lambda x: x["name"])

    def create_folder(self, parent_path, name):
        """Create a folder under parent_path; return {path, fid}."""
        name = (name or "").strip().strip("/")
        if not name or "/" in name:
            raise SaveError("文件夹名称不能为空或包含 /")
        parent = (parent_path or "").strip().strip("/")
        full = (("/" + parent) if parent else "") + "/" + name
        return {"path": full, "fid": self.ensure_dir(full)}

    # --- 转存与重命名 ---
    def save_files(self, fid_list, token_list, to_pdir_fid, pwd_id, stoken):
        d = self.call("POST", "/1/clouddrive/share/sharepage/save", query={
            "uc_param_str": "", "app": "clouddrive",
            "__dt": _request_nonce(),
            "__t": time.time(),
        }, body={
            "fid_list": fid_list, "fid_token_list": token_list,
            "to_pdir_fid": to_pdir_fid, "pwd_id": pwd_id, "stoken": stoken,
            "pdir_fid": "0", "scene": "link",
        })
        return d.get("task_id")

    def wait_task(self, task_id):
        for i in range(TASK_MAX_POLL):
            d = self.call("GET", "/1/clouddrive/task", query={
                "uc_param_str": "", "task_id": task_id, "retry_index": i,
                "__dt": _request_nonce(),
                "__t": time.time(),
            })
            status = d.get("status")
            if status == 2:
                return d
            if status not in (None, 0, 1):
                raise SaveError(f"转存任务异常：status={status}")
            time.sleep(TASK_POLL_INTERVAL)
        raise SaveError("转存任务等待超时")

    def rename(self, fid, file_name):
        return self.call("POST", "/1/clouddrive/file/rename",
                         query={"uc_param_str": ""},
                         body={"fid": fid, "file_name": file_name})

    def delete_files(self, fids):
        """Move files to trash (action_type=2) and wait for the delete task."""
        d = self.call("POST", "/1/clouddrive/file/delete",
                      query={"uc_param_str": ""},
                      body={"action_type": 2, "exclude_fids": [],
                            "filelist": [str(x) for x in fids]})
        if isinstance(d, dict) and d.get("task_id") and not d.get("finish"):
            return self.wait_task(d["task_id"])
        return d


# --- 重命名占位符：取值解析（自写实现） ---
_CN_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")
_CN_VER_RE = re.compile(r"[\u4e00-\u9fff]+版")
_TEMPLATE_YEAR_RE = re.compile(r"(?<!\d)(?:18|19|20)\d{2}(?!\d)")
_DATE_YMD_RE = re.compile(
    r"(?<!\d)(\d{4})\s*[-./年]\s*(\d{1,2})\s*[-./月]\s*(\d{1,2})\s*日?(?!\d)")
_DATE_Y2_RE = re.compile(
    r"(?<!\d)(\d{2})\s*[-./年]\s*(\d{1,2})\s*[-./月]\s*(\d{1,2})\s*日?(?!\d)")
_DATE_COMPACT_RE = re.compile(r"(?<!\d)(\d{4})(\d{2})(\d{2})(?!\d)")
_DATE_MD_RE = re.compile(r"(?<!\d)(\d{1,2})\s*[-./月]\s*(\d{1,2})\s*日?(?!\d)")
_S_TAG_RE = re.compile(r"[sS](\d{1,2})")
_S_TAG_EP_RE = re.compile(r"[sS](\d{1,2})(?=[eExX])")
_X_EP_RE = re.compile(r"(?i)(?<![a-z0-9])(\d{1,2})\s*x\s*(\d{1,4})(?![a-z0-9])")
_PART_CHARS = "上中下一二三四五六七八九十百千"
# {E} 的候选来源（按优先级）：SxxEyy → Exx/EPxx → 第N集 → [N] → 开头编号 → 独立短数字
_EP_TOKEN_RES = (
    re.compile(r"(?i)(?<![a-z0-9])s\d{1,2}[\s._-]?e(\d{1,4})(?:v\d+)?(?![a-z0-9])"),
    re.compile(r"(?i)(?<![a-z0-9])(?:ep[\s._-]?|e)(\d{1,4})(?:v\d+)?(?![a-z0-9])"),
    re.compile(r"第\s*(\d{1,4})\s*[集话回期部篇]"),
    re.compile(r"[\[\(【]\s*(\d{1,3})\s*[\]\)】]"),
    re.compile(r"^\s*[\[\(【]?\s*(\d{1,3})(?=\.\w+)"),
    re.compile(r"(?<![0-9A-Za-z])(\d{1,3})(?![0-9A-Za-z])"),
)


def _ext_token(file_name):
    """扩展名（不含点），无扩展名时返回空串。"""
    ext = os.path.splitext(file_name or "")[1]
    return ext[1:] if ext.startswith(".") else ext


def _chinese_token(file_name):
    m = _CN_RUN_RE.search(file_name or "")
    return m.group(0) if m else ""


def _version_token(file_name):
    m = _CN_VER_RE.search(file_name or "")
    return m.group(0) if m else ""


def _year_token(file_name):
    m = _TEMPLATE_YEAR_RE.search(file_name or "")
    return m.group(0) if m else ""


def _date_token(file_name):
    """日期统一成 YYYYMMDD；两位年份按 20xx 补全，只写了月日时补当前年份。"""
    s = file_name or ""
    m = _DATE_YMD_RE.search(s)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1 <= mo <= 12 and 1 <= d <= 31:
            return f"{y:04d}{mo:02d}{d:02d}"
    m = _DATE_Y2_RE.search(s)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1 <= mo <= 12 and 1 <= d <= 31:
            return f"{2000 + y:04d}{mo:02d}{d:02d}"
    m = _DATE_COMPACT_RE.search(s)
    if m:
        mo, d = int(m.group(2)), int(m.group(3))
        if 1 <= mo <= 12 and 1 <= d <= 31:
            return f"{int(m.group(1)):04d}{mo:02d}{d:02d}"
    m = _DATE_MD_RE.search(s)
    if m:
        mo, d = int(m.group(1)), int(m.group(2))
        if 1 <= mo <= 12 and 1 <= d <= 31:
            return f"{time.localtime().tm_year:04d}{mo:02d}{d:02d}"
    return ""


def _s_token(file_name):
    """文件名里字面写出的季号文本（保留原样，如 S2 / S02），取不到返回空串。"""
    s = file_name or ""
    m = _S_TAG_EP_RE.search(s) or _S_TAG_RE.search(s)
    return m.group(1) if m else ""


def _episode_token(file_name):
    """提取集号原始数字串（保留文件名里的前导零），取不到返回空串。"""
    s = file_name or ""
    m = _X_EP_RE.search(s)
    if m:
        return m.group(2)
    for rx in _EP_TOKEN_RES:
        m = rx.search(s)
        if m:
            return m.group(1)
    return ""


def _part_token(file_name):
    """提取「上/中/下/一/二…」这类分段标记。"""
    s = file_name or ""
    m = re.search(r"[第集期话部篇季]\s*([" + _PART_CHARS + r"])", s)
    if m:
        return m.group(1)
    m = re.search(r"([" + _PART_CHARS + r"])", s)
    return m.group(1) if m else ""


class RenameTemplate:
    """把文件名按任务规则改写：可选正则替换 + 占位符展开。

    支持的占位符：{TASKNAME} 任务名；{SEASON}/{EPISODE} 智能解析的季/集
    （S02 / E07；季号缺失时省略该变量，集号解析不到时保留原名）；
    {EXT} 扩展名；{S}/{SXX} 文件名中写出的季号文本（{SXX} 缺失回退 S01）、{E} 集号；
    {YEAR} 年份、{DATE} 年月日、{CHINESE} 中文片段、{VER}「xx版」、{PART} 分段。
    预设 pattern "TV"：把可识别季集的文件改名为 SxxEyy.后缀。
    """

    PRESETS = ("TV",)

    def __init__(self, task_name=""):
        self.task_name = task_name or ""

    def _expand(self, text, file_name):
        """把 text 里出现的占位符替换为 file_name 对应的取值。"""
        season = _s_token(file_name)
        values = {
            "{TASKNAME}": self.task_name,
            "{EXT}": _ext_token(file_name),
            "{CHINESE}": _chinese_token(file_name),
            "{DATE}": _date_token(file_name),
            "{YEAR}": _year_token(file_name),
            "{S}": season,
            "{SXX}": f"S{season}" if season else "S01",
            "{E}": _episode_token(file_name),
            "{PART}": _part_token(file_name),
            "{VER}": _version_token(file_name),
        }
        for token, value in values.items():
            if token in text:
                text = text.replace(token, value)
        # 历史遗留的 {I...} 占位符没有对应取值，直接移除，避免字面量进入文件名
        return re.sub(r"\{I\d*\}", "", text)

    def render(self, pattern, replace, file_name):
        """按任务的 pattern/replace 生成新文件名；无法改写时返回原名。"""
        pattern = (pattern or "").strip()
        replace = (replace or "").strip()
        if pattern == "TV":
            return self._render_preset(file_name, replace)
        if not replace:
            return file_name
        text = replace
        # 季集变量先按 episode_key 的解析结果填充
        if "{SEASON}" in text or "{EPISODE}" in text:
            key = episode_key(file_name)
            if not key:
                return file_name
            s, e = key
            if "{EPISODE}" in text:
                if s:
                    text = text.replace("{SEASON}", "S" + f"{s:02d}")
                else:
                    text = _drop_token(text, "{SEASON}")
                text = text.replace("{EPISODE}", "E" + f"{e:02d}")
            else:
                if not s:
                    return file_name
                text = text.replace("{SEASON}", "S" + f"{s:02d}")
        text = self._expand(text, file_name)
        if pattern and text:
            try:
                return re.sub(pattern, text, file_name)
            except re.error:
                return file_name
        return text

    def _render_preset(self, file_name, replace):
        """预设规则 TV：季集统一写成 SxxEyy，后接原扩展名。"""
        key = episode_key(file_name)
        if not key:
            return file_name
        s, e = key
        if replace:
            text = replace.replace("{SEASON}", f"S{s:02d}" if s else "")
            text = text.replace("{EPISODE}", f"E{e:02d}")
            return self._expand(text, file_name)
        code = f"S{s:02d}E{e:02d}" if s else f"E{e:02d}"
        ext = _ext_token(file_name)
        return f"{code}.{ext}" if ext else code

    @staticmethod
    def name_taken(file_name, existing_names):
        """主文件名（忽略扩展名）是否已存在于 existing_names。"""
        stems = {os.path.splitext(x)[0] for x in (existing_names or ())}
        return os.path.splitext(file_name or "")[0] in stems


def compile_task_patterns(pattern, replace):
    """Validate a task's rename pattern/replace at config time; raise ValueError."""
    if not pattern or pattern in RenameTemplate.PRESETS:
        return
    try:
        re.compile(pattern)
    except re.error as e:
        raise ValueError(f"重命名正则不合法：{pattern}（{e}）") from e
    if replace:
        try:
            re.sub(pattern, replace, "")
        except re.error as e:
            raise ValueError(f"重命名替换式不合法：{replace}（{e}）") from e


# --- 编号增量（仅最新模式） ---
# 已有文件命名规则可能与当前任务不同，因此基于原始文件名做鲁棒解析，
# 并按「系列 + 季 + 集」建立基线，避免重命名规则/多剧混存造成误判。
_SEASON_EP_RE = re.compile(
    r"(?i)(?<![a-z0-9])s?(\d{1,2})\s*[-_.x]?\s*e(\d{1,4})(?:v\d)?(?![a-z0-9])")
_SEASON_WORD_RE = re.compile(r"(?i)season\s*(\d{1,2})\s*episode\s*(\d{1,4})")
_SEASON_X_RE = re.compile(r"(?i)(?<![a-z0-9])(\d{1,2})\s*[xX]\s*(\d{1,4})(?![a-z0-9])")
_EP_TAG_RE = re.compile(r"(?i)(?<![a-z0-9])ep?(\d{1,4})(?:v\d)?(?![a-z0-9])")
_CN_EP_RE = re.compile(r"第\s*([零一二三四五六七八九十百\d]{1,4})\s*[集话回]")
_CN_SEASON_RE = re.compile(r"第\s*([零一二三四五六七八九十百\d]{1,3})\s*季")
_BRACKET_NUM_RE = re.compile(r"[\[\(【]\s*(\d{1,4})\s*[\]\)】]")
_BARE_NUM_RE = re.compile(
    r"(?i)(?:^|[\s._\-~～])(0?\d|[1-9]\d{1,2})(?=\.|$|[\s._\-~～])")
# 文件名开头（可带括号）的独立数字：如「102.mkv」「105~[H265][...].mp4」，通常就是编号
_LEAD_EP_RE = re.compile(r"^\s*[\[\(【]?\s*(\d{1,3})\s*(?=[.\-_~～\s\]\)】]|$)")
# 解析集数前需屏蔽的噪音：日期（2026.12.25 里的 12 不是集数）、年份、分辨率、编码、括号内容
_DATE_RE = re.compile(
    r"(?<!\d)(?:19|20)\d{2}\s*[.\-/年]\s*\d{1,2}(?:\s*[.\-/月]\s*\d{1,2}\s*日?)?(?!\d)")
_YEAR_RE = re.compile(r"(?<![0-9A-Za-z])(?:19|20)\d{2}(?![0-9A-Za-z])")
_NOISE_TOKEN_RE = re.compile(
    r"(?i)(?<![a-z0-9])(?:4k|8k|2160p|1440p|1080p|720p|576p|480p|360p|"
    r"h\.?264|h\.?265|x\.?264|x\.?265|hevc|avc|aac|ac3|eac3|dts|"
    r"10bit|8bit|hdr10\+?|hdr|dv|dolby|web-?dl|webrip|bluray|bdrip|hdtv|"
    r"remux|proper|repack)(?![a-z0-9])")
_BRACKET_CONTENT_RE = re.compile(r"[\[\(【（][^\]\)】）]*[\]\)】）]")
_CN_DIGITS = {"零": 0, "一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
              "六": 6, "七": 7, "八": 8, "九": 9}
_RESOLUTIONS = {240, 360, 480, 720, 1080, 1440, 2160, 4320}
# 用于推断系列名时剔除的噪音标记
_NOISE_RE = re.compile(
    r"(?i)(?:season\s*\d{1,2}\s*episode\s*\d{1,4}|"
    r"s?\d{1,2}\s*[-_.x]?\s*e\d{1,4}(?:v\d)?|"
    r"ep?\d{1,4}(?:v\d)?|第[零一二三四五六七八九十百\d]{1,4}[集话回]|"
    r"[\[\(【][^\]\)】]{0,24}[\]\)】]|"
    r"\b(?:19|20)\d{2}\b|"
    r"\b(?:4k|8k|hdr|dv|dolby|10bit|web-?dl|blu-?ray|bdrip|hdtv|"
    r"x264|x265|h264|h265|hevc|aac|ac3|dts|"
    r"2160p|1440p|1080p|720p|480p|360p)\b|"
    r"[._\-]+)"
)

# 括号中的年份 / 分辨率误判保护在 _is_episode_number 里统一处理
_BRACKET_NUM_ITER = re.compile(r"[\[\(【]\s*(\d{1,4})\s*[\]\)】]")


def _cn_to_int(s):
    if s.isdigit():
        return int(s)
    if "百" in s:
        a, _, b = s.partition("百")
        hundreds = _CN_DIGITS.get(a, 1) if a else 1
        rest = _cn_to_int(b) if b else 0
        return hundreds * 100 + rest
    if "十" in s:
        a, _, b = s.partition("十")
        tens = _CN_DIGITS.get(a, 1) if a else 1
        ones = _CN_DIGITS.get(b, 0) if b else 0
        return tens * 10 + ones
    return _CN_DIGITS.get(s, 0)


def _is_episode_number(v):
    """Reject years, resolutions and out-of-range numbers mistaken for episodes."""
    return 0 < v < 1000 and not (1900 <= v <= 2100) and v not in _RESOLUTIONS


def _strip_episode_noise(name):
    """Remove dates, years, resolutions/codecs and bracketed tags before bare-number parsing."""
    s = _BRACKET_CONTENT_RE.sub(" ", name or "")
    s = _DATE_RE.sub(" ", s)
    s = _YEAR_RE.sub(" ", s)
    s = _NOISE_TOKEN_RE.sub(" ", s)
    return s


def _drop_token(replace, token):
    """Remove a placeholder together with one adjacent separator (keeps names tidy)."""
    for sep in (".", "-", "_", " "):
        if token + sep in replace:
            return replace.replace(token + sep, "", 1)
        if sep + token in replace:
            return replace.replace(sep + token, "", 1)
    return replace.replace(token, "")


def episode_key(filename):
    """Return (season, episode) parsed from a filename, or None.

    Season 0 means the filename carries no season info. Dates, years,
    resolutions and codecs are ignored so they are never mistaken for episodes.

    Examples: Show.S02E17.mkv -> (2, 17); 第18集.mp4 -> (0, 18);
    01x17.mkv -> (1, 17); [H265][组]Show.17.mkv -> (0, 17);
    105~[H265.AAC][2026.12.25].mp4 -> (0, 105).
    """
    name = filename or ""
    # 中文「第X季」优先作为季号来源（如「第2季第7集」「第二季 第07集」）
    cn_season = 0
    mcs = _CN_SEASON_RE.search(name)
    if mcs:
        sv = _cn_to_int(mcs.group(1))
        if 0 < sv < 100:
            cn_season = sv
    m = (_SEASON_WORD_RE.search(name) or _SEASON_EP_RE.search(name)
         or _SEASON_X_RE.search(name))
    if m:
        s, e = int(m.group(1)), int(m.group(2))
        if _is_episode_number(e):
            return cn_season or s, e
    m = _EP_TAG_RE.search(name)
    if m:
        e = int(m.group(1))
        if _is_episode_number(e):
            return cn_season, e
    m = _CN_EP_RE.search(name)
    if m:
        v = _cn_to_int(m.group(1))
        if _is_episode_number(v):
            return cn_season, v
    # 开头的独立数字优先当作编号（如「102.mkv」「105~[H265][2026.12.25].mp4」）
    m = _LEAD_EP_RE.match(os.path.splitext(name)[0])
    if m:
        v = int(m.group(1))
        if _is_episode_number(v):
            return cn_season, v
    # 括号数字可能是集数，也可能是年份/分辨率/编号，逐个尝试
    for m in _BRACKET_NUM_ITER.finditer(name):
        v = int(m.group(1))
        if _is_episode_number(v):
            return cn_season, v
    # 去掉日期/年份/分辨率/编码/括号内容后再找裸数字，避免把日期里的 12 当集数
    clean = _strip_episode_noise(name)
    for m in _BARE_NUM_RE.finditer(clean):
        v = int(m.group(1))
        if _is_episode_number(v):
            return cn_season, v
    return None


def series_key(filename):
    """Best-effort normalized series title; '' when unavailable (e.g. 'S01E17.mkv')."""
    s = os.path.splitext(filename or "")[0]
    for pat in (_SEASON_WORD_RE, _SEASON_EP_RE, _SEASON_X_RE,
                _EP_TAG_RE, _CN_EP_RE, _BRACKET_NUM_ITER):
        s = pat.sub(" ", s)
    s = _NOISE_RE.sub(" ", s)
    s = _DATE_RE.sub(" ", s)
    s = _YEAR_RE.sub(" ", s)
    s = _NOISE_TOKEN_RE.sub(" ", s)
    # 剔除独立的裸编号段（如 Show.17.mkv、105~[H265]... 中的 17 / 105）
    s = re.sub(r"(?:^|[\s._\-~～])\d{1,4}(?=[\s._\-~～]|$)", " ", s)
    s = re.sub(r"[^\w\u4e00-\u9fff]+", "", s).lower()
    return s


class EpisodeCatalog:
    """Existing-episode baseline built from arbitrary historical filenames."""

    def __init__(self, filenames=()):
        self.by_series = {}  # series_key -> [(season, episode), ...]
        self.all_keys = []
        for name in filenames:
            self.add(name)

    def add(self, filename, key=None, series=None):
        k = key or episode_key(filename)
        if not k:
            return
        sk = series if series is not None else series_key(filename)
        self.by_series.setdefault(sk, []).append(k)
        self.all_keys.append(k)

    def is_covered(self, key, series=""):
        """True when the candidate episode is already covered by existing files."""
        if key is None or not self.all_keys:
            return False
        s, e = key
        # 优先按同系列比较；若历史文件丢失剧名（'' 组），回退全局基线；
        # 若已有文件都能识别系列而候选是新系列，则不套用别的剧的集数。
        if series and series in self.by_series:
            pool = self.by_series[series]
        elif "" in self.by_series:
            pool = self.all_keys
        elif series:
            return False
        else:
            pool = self.all_keys
        # 基线全部无季号：忽略候选季号，只按集数比较
        if all(se == 0 for se, _ in pool):
            return e <= max(ep for _, ep in pool)
        if s > 0:
            same = [ep for se, ep in pool if se == s]
            return (e <= max(same)) if same else False
        # 候选无季号，与基线中最大集数比较（保守，避免重复存旧集）
        return e <= max(ep for _, ep in pool)


def is_older_episode(cand, existing_keys, series="", existing_series=None):
    """Backward-compatible wrapper around EpisodeCatalog."""
    if cand is None or not existing_keys:
        return False
    cat = EpisodeCatalog.__new__(EpisodeCatalog)
    cat.all_keys = list(existing_keys)
    if existing_series is not None:
        cat.by_series = {}
        for k, sk in zip(existing_keys, existing_series):
            cat.by_series.setdefault(sk or "", []).append(k)
    else:
        cat.by_series = {"": list(existing_keys)}
    return cat.is_covered(cand, series)


def collect_share_files(client, pwd_id, stoken, pdir_fid, recursive=False, depth=0):
    """Collect files from a share; descend into subfolders only when recursive."""
    items = client.list_share_files(pwd_id, stoken, pdir_fid)
    out = []
    for f in items:
        if f.get("dir"):
            if recursive and depth < 8:
                sub = f.get("fid")
                if sub:
                    out.extend(collect_share_files(client, pwd_id, stoken, sub, True, depth + 1))
        else:
            out.append(f)
    return out


def prune_keep_latest(client, pdir_fid, keep_n):
    """Keep only the newest `keep_n` files by episode number in a directory.

    Ranking is based on the episode number parsed from the file name (season,
    episode), largest first; files without a parseable episode sort last.
    Returns {deleted, deleted_files, note}. AuthExpiredError propagates; other
    errors are reported in note so a delete failure never breaks a real save.
    """
    try:
        keep_n = max(1, int(keep_n))
    except (TypeError, ValueError):
        keep_n = 3
    items = [f for f in client.list_dir(pdir_fid) if not f.get("dir")]
    if len(items) <= keep_n:
        return {"deleted": 0, "deleted_files": [], "note": ""}

    def sort_key(f):
        k = episode_key(f.get("file_name", ""))
        upd = f.get("updated_at") or 0
        # 有集数优先，按季、集降序；无集数排最后，同级按更新时间
        return (1, k[0], k[1], upd) if k else (0, 0, 0, upd)

    drop = sorted(items, key=sort_key, reverse=True)[keep_n:]
    pairs = [(str(f["fid"]), f.get("file_name", "")) for f in drop if f.get("fid")]
    deleted, deleted_files, errs = 0, [], []
    for i in range(0, len(pairs), MAX_BATCH):
        batch = pairs[i:i + MAX_BATCH]
        try:
            client.delete_files([fid for fid, _ in batch])
            deleted += len(batch)
            deleted_files.extend(name for _, name in batch)
        except AuthExpiredError:
            raise
        except SaveError as e:
            errs.append(str(e))
    return {
        "deleted": deleted,
        "deleted_files": deleted_files,
        "note": f"清理旧文件失败：{'；'.join(errs[:2])}" if errs else "",
    }


def plan_unify_names(client, task):
    """Compute what renaming all files in the task's folder would do (no writes).

    All files are mapped through the task's RenameTemplate pattern/replace. Files
    that map to the same target name are grouped: one is kept (prefer the one
    already matching the target, then the largest), the rest are marked for
    deletion. Returns a plan with actions, counts and a fingerprint of the
    folder state so the execution can detect changes since the preview.
    """
    savepath = task_savepath(task)
    pattern = (task.get("pattern") or "").strip()
    replace = (task.get("replace") or "").strip()
    if not pattern and not replace:
        raise SaveError("该任务未配置重命名规则，请先编辑任务设置命名规范后再统一命名")
    pdir_fid, exists = client.resolve_dir(savepath)
    if not exists or not pdir_fid or str(pdir_fid) == "0":
        raise SaveError(f"转存目录不存在：{savepath or '(空)'}")
    all_items = client.list_dir(pdir_fid)
    items = [f for f in all_items
             if not f.get("dir") and f.get("file_name") and f.get("fid")]
    dirs_ignored = sum(1 for f in all_items if f.get("dir"))
    tpl = RenameTemplate(task.get("name", ""))
    # 目标名分组（不区分大小写）：同一目标名的文件只保留一个
    groups = {}
    for f in items:
        orig = f.get("file_name", "")
        target = tpl.render(pattern, replace, orig) or orig
        groups.setdefault(target.casefold(), []).append((f, orig, target))

    actions = []
    for cands in groups.values():
        def rank(i):
            f, orig, target = cands[i]
            return (1 if orig == target else 0,
                    int(f.get("size") or 0),
                    int(f.get("updated_at") or 0),
                    -i)
        keep_idx = max(range(len(cands)), key=rank)
        keep_f, keep_orig, keep_target = cands[keep_idx]
        actions.append({
            "fid": str(keep_f["fid"]), "orig": keep_orig, "target": keep_target,
            "action": "keep" if keep_orig == keep_target else "rename",
        })
        for i, (f, orig, target) in enumerate(cands):
            if i == keep_idx:
                continue
            actions.append({
                "fid": str(f["fid"]), "orig": orig, "target": target,
                "action": "delete", "keep_orig": keep_orig, "keep_target": keep_target,
            })
    order = {"delete": 0, "rename": 1, "keep": 2}
    actions.sort(key=lambda a: (order[a["action"]], a["orig"].casefold()))
    renamed = sum(1 for a in actions if a["action"] == "rename")
    unchanged = sum(1 for a in actions if a["action"] == "keep")
    deleted = sum(1 for a in actions if a["action"] == "delete")
    fp_src = json.dumps({
        "task": [task.get("id"), task.get("name"), savepath, pattern, replace],
        "files": sorted([str(f["fid"]), f.get("file_name", "")] for f in items),
    }, ensure_ascii=False, sort_keys=True)
    fingerprint = hashlib.sha256(fp_src.encode("utf-8")).hexdigest()
    return {
        "savepath": savepath, "total": len(items), "dirs_ignored": dirs_ignored,
        "renamed": renamed, "unchanged": unchanged, "deleted": deleted,
        "actions": actions, "fingerprint": fingerprint,
    }


def unify_names(client, task, apply=False, fingerprint=None):
    """Unify file names in the task's save folder.

    apply=False (default): only compute the plan, never modifies the drive.
    apply=True: verify the folder still matches the previewed fingerprint (when
    given), then delete duplicate-target files (one is kept) and rename the
    rest to the task's naming rule. Renames use a temp-name first pass so a
    target name still held by another file never blocks a rename.

    Returns plan counts + {applied, failed, errors, note, deleted_files};
    AuthExpiredError propagates, other per-file failures are collected.
    """
    plan = plan_unify_names(client, task)
    plan.update({"applied": False, "failed": 0, "errors": [],
                 "deleted_files": [], "note": ""})
    if not apply:
        parts = [f"将重命名 {plan['renamed']} 个", f"删除重名 {plan['deleted']} 个",
                 f"保持不变 {plan['unchanged']} 个"]
        if plan["dirs_ignored"]:
            parts.append(f"忽略文件夹 {plan['dirs_ignored']} 个")
        plan["note"] = "，".join(parts)
        return plan
    if fingerprint and fingerprint != plan["fingerprint"]:
        raise SaveError("保存目录中的文件在预览后已发生变化，请重新点击「统一命名」查看最新计划")
    plan["applied"] = True
    acts = plan["actions"]
    errs = []

    dup_actions = [a for a in acts if a["action"] == "delete"]
    deleted, deleted_files = 0, []
    for i in range(0, len(dup_actions), MAX_BATCH):
        batch = dup_actions[i:i + MAX_BATCH]
        try:
            client.delete_files([a["fid"] for a in batch])
            deleted += len(batch)
            deleted_files.extend(a["orig"] for a in batch)
        except AuthExpiredError:
            raise
        except SaveError as e:
            errs.append(f"删除重名文件失败：{e}")

    # 两阶段重命名：先改临时名，再改成目标名，避免目标名被其他待改名文件占用
    rename_actions = [a for a in acts if a["action"] == "rename"]
    staged = []
    failed = 0
    for idx, a in enumerate(rename_actions):
        ext = os.path.splitext(a["orig"])[1]
        tmp = f".qs_rename_{a['fid']}_{idx}{ext}"
        try:
            client.rename(a["fid"], tmp)
            staged.append(a)
        except AuthExpiredError:
            raise
        except SaveError as e:
            failed += 1
            errs.append(f"重命名 {a['orig']} 失败：{e}")
    renamed = 0
    for a in staged:
        try:
            client.rename(a["fid"], a["target"])
            renamed += 1
        except AuthExpiredError:
            raise
        except SaveError as e:
            failed += 1
            errs.append(f"重命名 {a['orig']} → {a['target']} 失败：{e}")
            try:
                client.rename(a["fid"], a["orig"])  # 尽量恢复原名，避免停留在临时名
            except Exception:
                pass

    parts = [f"已重命名 {renamed} 个", f"已删除重名 {deleted} 个",
             f"未变化 {plan['unchanged']} 个"]
    if failed:
        parts.append(f"失败 {failed} 个")
    if errs:
        parts.append("；".join(errs[:3]))
    plan.update({"renamed": renamed, "deleted": deleted,
                 "deleted_files": deleted_files, "failed": failed,
                 "errors": errs, "note": "，".join(parts)})
    return plan


def save_resource(client, task, resource):
    """Save one shared resource into the task's target folder.

    Returns a dict with counts, saved file names and messages:
    {saved, skipped, renamed, errors, note, saved_files}.
    """
    url = resource["url"]
    pwd_id, passcode, pdir_fid, _ = client.parse_share_url(url)
    stoken = client.get_stoken(pwd_id, passcode)
    recursive = bool(task.get("recursive", False))
    root_items = client.list_share_files(pwd_id, stoken, pdir_fid)
    # 分享常见「根目录仅一个文件夹包住全部文件」；未开递归时也应自动进入这一层，
    # 否则 collect_share_files 会跳过所有目录导致误判为「分享为空」。
    if len(root_items) == 1 and root_items[0].get("dir") and root_items[0].get("fid"):
        pdir_fid = root_items[0]["fid"]
        root_items = client.list_share_files(pwd_id, stoken, pdir_fid)
    share_files = collect_share_files(client, pwd_id, stoken, pdir_fid, recursive)
    if not share_files:
        n_dir = sum(1 for f in root_items if f.get("dir"))
        if root_items and n_dir == len(root_items) and not recursive:
            note = (f"分享目录只有 {n_dir} 个文件夹、没有直接文件，"
                    "且任务未开启「递归子目录」，请勾选递归后重试")
        elif not root_items:
            note = ("分享链接未返回任何文件（可能分享已失效、需提取码或接口返回结构变化），"
                    f"pwd_id={pwd_id}")
        else:
            note = f"分享链接内没有可转存的文件（根目录 {len(root_items)} 项）"
        return {"saved": 0, "skipped": 0, "renamed": 0, "errors": 0,
                "note": note, "saved_files": []}

    to_pdir_fid = client.ensure_dir(task_savepath(task))
    existing = [f.get("file_name", "") for f in client.list_dir(to_pdir_fid)]
    latest_only = bool(task.get("latest_only", False))
    catalog = EpisodeCatalog(existing) if latest_only else None
    tpl = RenameTemplate(task.get("name", ""))
    pattern = task.get("pattern", "")
    replace = task.get("replace", "")
    keep_latest = bool(task.get("keep_latest", False))
    keep_latest_n = task.get("keep_latest_n", 3)
    allowed_exts = allowed_extensions(task.get("file_types"))

    def prune_and_note(base_note):
        """After a save, drop older files beyond keep_latest_n; append a summary."""
        if not keep_latest:
            return base_note, 0, []
        try:
            pr = prune_keep_latest(client, to_pdir_fid, keep_latest_n)
        except AuthExpiredError:
            raise
        except SaveError as e:
            return (base_note + "；" if base_note else "") + f"清理旧文件失败：{e}", 0, []
        extra = ""
        if pr["deleted"]:
            names = "、".join(pr["deleted_files"][:3])
            more = "等" if len(pr["deleted_files"]) > 3 else ""
            extra = (f"清理旧文件 {pr['deleted']} 个（{names}{more}），"
                     f"仅保留最新 {keep_latest_n} 个")
        if pr["note"]:
            extra = (extra + "；" if extra else "") + pr["note"]
        return ((base_note + "；" if base_note else "") + extra), pr["deleted"], pr["deleted_files"]

    need = []
    seen_episodes = set()
    type_filtered = 0
    for f in share_files:
        orig = f.get("file_name", "")
        if not orig:
            continue
        if allowed_exts and os.path.splitext(orig)[1].lower() not in allowed_exts:
            type_filtered += 1
            continue
        target = orig if f.get("dir") else tpl.render(pattern, replace, orig)
        if RenameTemplate.name_taken(target, existing):
            continue
        # 同一批内重名也跳过（忽略后缀，仅比较主文件名）
        stem = os.path.splitext(target)[0]
        if any(os.path.splitext(x["target"])[0] == stem for x in need):
            continue
        if latest_only:
            # 以原始文件名为准：已有文件命名规则未必等于当前任务的重命名规则，
            # 故不能依赖 target（可能被重命名规则改写季号/格式）来判断集数。
            key = episode_key(orig) or episode_key(target)
            series = series_key(orig) or series_key(target)
            if key:
                # 只与「转存前网盘已有」的集数比较，本批新集数不加入比较基线，
                # 避免已有第1集、本批含第2/3集时存了第3集却跳过第2集。
                if catalog.is_covered(key, series):
                    continue
                ep_key = (series, key)
                if ep_key in seen_episodes:
                    continue
                seen_episodes.add(ep_key)
        need.append({
            "fid": f.get("fid"), "token": f.get("share_fid_token", ""),
            "orig": orig, "target": target, "dir": bool(f.get("dir")),
            "size": f.get("size", 0),
        })

    if not need:
        if type_filtered == len(share_files):
            note = "分享内文件均不属于所选类型，全部跳过"
        elif latest_only:
            note = "目录已包含本次全部文件，无需转存"
        else:
            note = "目标目录已有同名文件，全部跳过"
        note, deleted, deleted_files = prune_and_note(note)
        return {"saved": 0, "skipped": len(share_files), "renamed": 0,
                "errors": 0, "note": note, "saved_files": [],
                "deleted": deleted, "deleted_files": deleted_files}

    saved_fids, saved_files, renamed, errs = [], [], 0, []
    for i in range(0, len(need), MAX_BATCH):
        batch = need[i:i + MAX_BATCH]
        task_id = client.save_files(
            [x["fid"] for x in batch], [x["token"] for x in batch],
            to_pdir_fid, pwd_id, stoken,
        )
        if not task_id:
            errs.append("提交转存任务未返回 task_id")
            continue
        d = client.wait_task(task_id)
        new_fids = ((d.get("save_as") or {}).get("save_as_top_fids") or [])
        if len(new_fids) != len(batch):
            errs.append(f"转存结果数量不匹配（{len(new_fids)}/{len(batch)}）")
            continue
        for item, new_fid in zip(batch, new_fids):
            saved_fids.append(new_fid)
            saved_files.append({"name": item["target"], "orig": item["orig"]})
            if not item["dir"] and item["target"] != item["orig"]:
                try:
                    client.rename(str(new_fid), item["target"])
                    renamed += 1
                except SaveError as e:
                    errs.append(f"重命名 {item['orig']} 失败：{e}")

    note, deleted, deleted_files = prune_and_note("；".join(errs[:3]))
    return {
        "saved": len(saved_fids), "skipped": len(share_files) - len(need),
        "renamed": renamed, "errors": len(errs),
        "note": note, "saved_files": saved_files,
        "deleted": deleted, "deleted_files": deleted_files,
    }


AVATAR_MAX_BYTES = 3 << 20  # 头像体积上限 3MB


def fetch_avatar(url):
    """服务端代取账号头像，返回 (bytes, content_type)。

    手机端 WebView 无法直接加载夸克 CDN 头像（外链被拦/防盗链/混合内容），
    改由应用后端下载后通过同源接口返回，浏览器与飞牛 App 表现一致。
    """
    url = (url or "").strip()
    if not url:
        raise SaveError("头像地址为空")
    if url.startswith("//"):
        url = "https:" + url
    if not url.lower().startswith(("http://", "https://")):
        raise SaveError("头像地址不合法")
    headers = {
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        "Referer": ORIGIN + "/",
        "User-Agent": UA,
    }
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            data = resp.read(AVATAR_MAX_BYTES + 1)
    except (TimeoutError, urllib.error.URLError, OSError) as e:
        raise SaveError(f"头像下载失败：{e}") from e
    if len(data) > AVATAR_MAX_BYTES:
        raise SaveError("头像文件过大")
    if not ctype.startswith("image/"):
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            ctype = "image/png"
        elif data[:3] == b"\xff\xd8\xff":
            ctype = "image/jpeg"
        elif data[:6] in (b"GIF87a", b"GIF89a"):
            ctype = "image/gif"
        elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            ctype = "image/webp"
        else:
            raise SaveError("头像响应不是图片")
    return data, ctype


def get_account_info(cookie):
    """Return the real Quark account nickname and avatar via pan.quark.cn/account/info."""
    cookie = (cookie or "").strip()
    if not cookie:
        raise SaveError("Cookie 未配置")
    url = f"https://pan.quark.cn/account/info?{urllib.parse.urlencode({'fr': 'pc', 'platform': 'pc'})}"
    headers = {
        "Cookie": cookie,
        "Origin": ORIGIN,
        "Referer": ORIGIN + "/",
        "Accept": "application/json",
        "User-Agent": UA,
    }
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            parsed = json.loads(resp.read(1 << 20))
    except urllib.error.HTTPError as e:
        raise AuthExpiredError(f"账号接口 HTTP {e.code}") from e
    except (TimeoutError, urllib.error.URLError) as e:
        raise SaveError(f"账号接口请求失败：{e.reason}") from e
    except ValueError as e:
        raise SaveError("账号接口响应不是合法 JSON") from e
    data = parsed.get("data") if isinstance(parsed, dict) else None
    if not isinstance(data, dict) or not data.get("nickname"):
        raise AuthExpiredError("Cookie 已失效或未登录，请更新 Cookie")
    avatar = data.get("avatarUri") or data.get("avatar") or ""
    return {"nickname": str(data["nickname"]), "avatar": str(avatar)}
