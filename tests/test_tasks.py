#!/usr/bin/env python3
"""Offline verification of QuarkGroupSave auto-save logic (no real Cookie needed)."""
import os
import re
import sys
import tempfile
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "server")))

import quark_save as qs
import quarkgroupsave as core

# --- 1. RenameTemplate ---
mr = qs.RenameTemplate("追更")
assert mr.render("", "", "电影.2024.4K.mp4") == "电影.2024.4K.mp4"
assert mr.render(r"^(\d+)\.mp4", r"S02E\1.mp4", "01.mp4") == "S02E01.mp4"
assert mr.render("TV", "", "Show.S01E02.1080p.mkv") == "S01E02.mkv"
assert mr.render("", "{YEAR}.{SXX}E{E}.{EXT}", "剧.2024.S02E03.mp4") == "2024.S02E03.mp4"
assert mr.render("", "{SXX}E{E}.{EXT}", "剧.第3集.mp4") == "S01E3.mp4"  # 无季时 {SXX} 回退 S01
assert mr.render("", "{TASKNAME}.{EXT}", "a.mp4") == "追更.mp4"
assert qs.RenameTemplate.name_taken("Movie.2024.mkv", ["Movie.2024.mp4"])  # 一律忽略后缀
assert not qs.RenameTemplate.name_taken("Other.mkv", ["Movie.2024.mp4"])
print("1. RenameTemplate + 忽略后缀去重 OK")

# --- 2. URL 解析 ---
pwd, code, pdir, paths = qs.DriveClient.parse_share_url("https://pan.quark.cn/s/abc123?pwd=xy9z")
assert (pwd, code, pdir) == ("abc123", "xy9z", "0")
fid32 = "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6"
pwd, code, pdir, paths = qs.DriveClient.parse_share_url(
    "https://pan.quark.cn/s/abc123?pwd=xy9z#/list/share/" + fid32 + "-demo%20A*101B")
assert (pwd, code, pdir) == ("abc123", "xy9z", fid32)
assert paths == [{"fid": fid32, "name": "demo A-B"}], paths
print("2. 分享链接解析 OK")

# --- 3. 任务配置校验 ---
cfg = core.default_config()
cfg["tasks"] = [{
    "id": "t1", "name": "4K", "enabled": True, "keywords": "4K|1080P",
    "savepath": "影视/电影", "latest_only": True, "recursive": True, "pattern": "TV", "replace": "",
    "ignore_ext": True,
}]
cfg = core.validate_config(cfg)
assert cfg["tasks"][0]["savepath"] == "/影视/电影"
assert cfg["tasks"][0]["latest_only"] is True
assert cfg["tasks"][0]["recursive"] is True
try:
    c2 = core.default_config()
    c2["tasks"] = [{"id": "t1", "savepath": "/x", "keywords": "[unclosed"}]
    core.validate_config(c2)
    raise AssertionError("非法正则应抛错")
except ValueError:
    pass
print("3. 任务配置校验 OK")

# --- 4. Mock DriveClient 跑转存链路 ---
class MockClient:
    def __init__(self, existing):
        self.existing = existing
        self.renames = []
        self.saves = []
    def parse_share_url(self, url):
        return qs.DriveClient.parse_share_url(url)
    def get_stoken(self, pwd_id, passcode=""):
        return "STOKEN"
    def list_share_files(self, pwd_id, stoken, pdir_fid="0"):
        if pdir_fid == "d1":
            return [{"fid": "f4", "share_fid_token": "tk4", "file_name": "Sub.S02E01.mkv", "dir": 0, "size": 400}]
        return [
            {"fid": "f1", "share_fid_token": "tk1", "file_name": "Movie.2024.mp4", "dir": 0, "size": 100},
            {"fid": "f2", "share_fid_token": "tk2", "file_name": "Movie.2024.mkv", "dir": 0, "size": 200},
            {"fid": "f3", "share_fid_token": "tk3", "file_name": "Show.S01E02.mkv", "dir": 0, "size": 300},
            {"fid": "d1", "share_fid_token": "", "file_name": "子目录", "dir": 1, "size": 0},
        ]
    def ensure_dir(self, path):
        return "DIR_FID"
    def list_dir(self, pdir_fid):
        return [{"fid": "x", "file_name": n, "dir": 0} for n in self.existing]
    def save_files(self, fid_list, token_list, to_pdir_fid, pwd_id, stoken):
        self.saves.append((fid_list, token_list, to_pdir_fid))
        return "TASK1"
    def wait_task(self, task_id):
        return {"save_as": {"save_as_top_fids": [f"new{i}" for i in range(len(self.saves[-1][0]))]}}
    def rename(self, fid, file_name):
        self.renames.append((fid, file_name))
        return {}

# Movie.2024.mp4 同名跳过；Movie.2024.mkv 忽略后缀同样跳过；Show.S01E02.mkv 转存并 TV 重命名
mc = MockClient(["Movie.2024.mp4"])
task = {"id": "t1", "name": "追更", "savepath": "/影视", "pattern": "TV", "replace": "", "ignore_ext": True}
res = qs.save_resource(mc, task, {"url": "https://pan.quark.cn/s/abc123"})
assert len(mc.saves) == 1 and mc.saves[0][0] == ["f3"], mc.saves
assert res["saved"] == 1 and res["skipped"] == 2, res
assert mc.renames == [("new0", "S01E02.mkv")], mc.renames
assert res["renamed"] == 1
print("4a. 转存链路（同名跳过 + 重命名 + 新 fid）OK")

# 递归子目录：开启后进入 d1 收集 f4；Movie.2024.mp4 与 .mkv 忽略后缀只存一份
mc2 = MockClient([])
task2 = dict(task, recursive=True)
res2 = qs.save_resource(mc2, task2, {"url": "https://pan.quark.cn/s/abc123"})
assert mc2.saves[0][0] == ["f1", "f3", "f4"], mc2.saves
assert res2["saved"] == 3, res2
print("4b. 递归子目录 + 忽略后缀去重 OK")

# 目录列举与创建
class DirClient:
    def __init__(self): self.created = []
    def resolve_dir(self, path): return ("0", True) if not path else ("F1", True)
    def list_dir(self, fid): return [
        {"fid": "F1", "file_name": "电影", "dir": 1},
        {"fid": "F2", "file_name": "剧集", "dir": 1},
        {"fid": "x1", "file_name": "a.mp4", "dir": 0},
    ]
    def ensure_dir(self, full): self.created.append(full); return "NEW"
dc = DirClient()
assert {f["name"] for f in qs.DriveClient.list_folders(dc, "")} == {"电影", "剧集"}
assert all(f["path"].startswith("/") for f in qs.DriveClient.list_folders(dc, ""))
assert qs.DriveClient.create_folder(dc, "/影视", "纪录片") == {"path": "/影视/纪录片", "fid": "NEW"}
print("4c. 网盘目录列举/创建 OK")

# --- 4d. 真实 file/sort(data.list) 与 path_list(data 为 list) 的目录浏览/创建 ---
class RealFormatClient(qs.DriveClient):
    def __init__(self):
        self.cookie = "k=v"
        self.calls = []
        self._dir_cache = {}
        self.folders = {"/来自：分享": "F1", "/来自：分享/剧集A": "S1", "/影视": "F2"}
        self.children = {
            "0": [{"fid": "F1", "file_name": "来自：分享", "dir": 1},
                  {"fid": "F2", "file_name": "影视", "dir": 1},
                  {"fid": "x1", "file_name": "a.mp4", "dir": 0}],
            "F1": [{"fid": "S1", "file_name": "剧集A", "dir": 1},
                   {"fid": "x2", "file_name": "b.mp4", "dir": 0}],
            "S1": [{"fid": "x3", "file_name": "c.mp4", "dir": 0}],
        }
    def call(self, method, path, query=None, body=None):
        self.calls.append((method, path, query, body))
        if path.endswith("/file/sort"):
            items = self.children.get((query or {}).get("pdir_fid"), [])
            return {"list": items, "metadata": {"_total": len(items)}}
        # 真实 path_list 的 data 直接是列表，只含已存在的路径
        if path.endswith("/file/info/path_list"):
            want = set((body or {}).get("file_path", []))
            return [{"file_path": p, "fid": fid} for p, fid in self.folders.items() if p in want]
        # 真实 mkdir 的 data 是单个 dict
        if path.endswith("/1/clouddrive/file") and method == "POST":
            full = (body or {}).get("dir_path", "")
            fid = "NEW" + str(len(self.folders) + 1)
            self.folders[full] = fid
            parent = full.rsplit("/", 1)[0] or "0"
            self.children.setdefault(parent, []).append(
                {"fid": fid, "file_name": full.rsplit("/", 1)[-1], "dir": 1})
            return {"fid": fid}
        return {}
rc = RealFormatClient()
assert {f["name"] for f in rc.list_folders("")} == {"来自：分享", "影视"}
assert rc.list_dir("0")[0]["file_name"] == "来自：分享"
assert rc.resolve_dir("来自：分享") == ("F1", True)
assert rc.calls[-1][3] == {"file_path": ["/来自：分享"], "namespace": "0"}
assert [f["name"] for f in rc.list_folders("/来自：分享")] == ["剧集A"]
assert rc.list_folders("/来自：分享/剧集A") == []
created = rc.create_folder("/来自：分享", "新目录")
assert created["path"] == "/来自：分享/新目录" and created["fid"].startswith("NEW")
assert rc.resolve_dir("来自：分享/新目录") == (created["fid"], True)
created2 = rc.create_folder("/新根/二级", "三级")
assert created2["path"] == "/新根/二级/三级"
assert rc.resolve_dir("新根/二级/三级") == (created2["fid"], True)
print("4d. 真实响应格式：进入子目录 / 创建目录 / 逐级创建 OK")

# --- 4e. 剧集编号解析与仅最新剧集增量 ---
assert qs.episode_key("Show.S02E17.mkv") == (2, 17)
assert qs.episode_key("第18集.mp4") == (0, 18)
assert qs.episode_key("S01E02.mkv") == (1, 2)
assert qs.episode_key("18.mkv") == (0, 18)
assert qs.episode_key("Movie.2024.mp4") is None
assert qs.is_older_episode((1, 17), [(1, 17), (1, 16)])
assert not qs.is_older_episode((1, 18), [(1, 17)])
assert not qs.is_older_episode((2, 1), [(1, 17)])
assert qs.is_older_episode((0, 17), [(1, 17)])
assert not qs.is_older_episode((0, 18), [(1, 17)])

class EpClient(MockClient):
    def __init__(self, existing, share_files):
        super().__init__(existing)
        self.share_files = share_files
    def list_share_files(self, *a, **k):
        return self.share_files

share = [{"fid": f"f{i}", "share_fid_token": f"t{i}",
          "file_name": f"Show.S01E{i:02d}.mkv", "dir": 0, "size": 100}
         for i in range(1, 21)]
t_latest = {"id": "t1", "name": "剧集", "savepath": "/剧集",
            "latest_only": True, "pattern": "TV", "replace": "", "ignore_ext": True}
ec = EpClient([f"Show.S01E{i:02d}.mkv" for i in range(1, 18)], share)
res = qs.save_resource(ec, t_latest, {"url": "https://pan.quark.cn/s/abc123"})
assert ec.saves[0][0] == ["f18", "f19", "f20"], ec.saves
assert res["saved"] == 3 and res["skipped"] == 17, res
assert ec.renames == [("new0", "S01E18.mkv"), ("new1", "S01E19.mkv"),
                      ("new2", "S01E20.mkv")], ec.renames
# 下次目录已有 1..20 → 只保存 21
share21 = share + [{"fid": "f21", "share_fid_token": "t21",
                    "file_name": "Show.S01E21.mkv", "dir": 0, "size": 100}]
ec2 = EpClient([f"S01E{i:02d}.mkv" for i in range(1, 21)], share21)
res2 = qs.save_resource(ec2, t_latest, {"url": "https://pan.quark.cn/s/abc123"})
assert ec2.saves[0][0] == ["f21"], ec2.saves
assert res2["saved"] == 1 and res2["skipped"] == 20, res2
print("4e. 仅最新剧集增量 OK")

# --- 4f. 更完美的剧集匹配：已有文件命名规则 ≠ 当前任务规则 ---
assert qs.episode_key("Show.01x17.mkv") == (1, 17)
assert qs.episode_key("Season 2 Episode 18.mkv") == (2, 18)
assert qs.episode_key("[4K][字幕组]Show.17.mkv") == (0, 17)
assert qs.episode_key("[2024]Show.17.mkv") == (0, 17)
assert qs.episode_key("Show.S01E17v2.mkv") == (1, 17)
assert qs.episode_key("第十七集.mp4") == (0, 17)
assert qs.episode_key("Movie.2024.1080p.mp4") is None
assert qs.episode_key("Show.1080p.mkv") is None
assert qs.series_key("Show.S01E17.1080p.WEB-DL.mkv") == "show"
assert qs.series_key("S01E17.mkv") == ""
assert qs.series_key("[4K][字幕组]Show.17.mkv") == "show"
assert qs.series_key("ShowA.S01E30.mkv") == "showa"
assert qs.series_key("ShowB.S01E17.mkv") == "showb"

# 4f-1 已有文件是原名 Show.S01E..，当前任务用硬编码季号重命名 ^(\d+)\.mp4 -> S02E\1.mp4
# 集数判断必须基于原名，不能被 target 的 S02 带偏
hard_task = {"id": "t1", "name": "剧", "savepath": "/剧集", "latest_only": True,
             "pattern": r"^(\d+)\.mp4", "replace": r"S02E\1.mp4", "ignore_ext": True}
share_bare = [{"fid": f"f{i}", "share_fid_token": f"t{i}",
               "file_name": f"{i:02d}.mp4", "dir": 0, "size": 100} for i in range(15, 20)]
ec = EpClient([f"Show.S01E{i:02d}.mkv" for i in range(1, 18)], share_bare)
res = qs.save_resource(ec, hard_task, {"url": "https://pan.quark.cn/s/abc123"})
assert ec.saves[0][0] == ["f18", "f19"], ec.saves  # 17 及以前跳过，18/19 保存
assert res["saved"] == 2, res

# 4f-2 目录历史文件无季号(17.mkv)，新文件带季号 S01E18 -> 只按集数比较
ec = EpClient(["17.mkv"], [
    {"fid": "f16", "share_fid_token": "t", "file_name": "Show.S01E16.mkv", "dir": 0},
    {"fid": "f18", "share_fid_token": "t", "file_name": "Show.S01E18.mkv", "dir": 0},
])
res = qs.save_resource(ec, t_latest, {"url": "https://pan.quark.cn/s/abc123"})
assert ec.saves[0][0] == ["f18"], ec.saves

# 4f-3 目录混存多个剧：只与同系列比较，新系列不套用别的剧集数
mixed = ["ShowA.S01E30.mkv", "ShowB.S01E17.mkv"]
share_mixed = [
    {"fid": "fa", "share_fid_token": "t", "file_name": "ShowA.S01E31.mkv", "dir": 0},
    {"fid": "fb18", "share_fid_token": "t", "file_name": "ShowB.S01E18.mkv", "dir": 0},
    {"fid": "fb16", "share_fid_token": "t", "file_name": "ShowB.S01E16.mkv", "dir": 0},
    {"fid": "fc", "share_fid_token": "t", "file_name": "ShowC.S01E05.mkv", "dir": 0},
]
ec = EpClient(mixed, share_mixed)
res = qs.save_resource(ec, t_latest, {"url": "https://pan.quark.cn/s/abc123"})
assert set(ec.saves[0][0]) == {"fa", "fb18", "fc"}, ec.saves

# 4f-4 历史文件重命名后丢失剧名(S01E17.mkv)，回退全局基线
ec = EpClient(["S01E17.mkv"], [
    {"fid": "f16", "share_fid_token": "t", "file_name": "Show.S01E16.mkv", "dir": 0},
    {"fid": "f18", "share_fid_token": "t", "file_name": "Show.S01E18.mkv", "dir": 0},
])
res = qs.save_resource(ec, t_latest, {"url": "https://pan.quark.cn/s/abc123"})
assert ec.saves[0][0] == ["f18"], ec.saves
print("4f. 更完美的剧集匹配（原名基准 / 多格式 / 季号归一化 / 多剧分组）OK")

# --- 5. App 集成：新消息触发任务检查 + 去重 ---
with tempfile.TemporaryDirectory() as d:
    app = core.App(d)
    c = core.default_config()
    c["cookie"] = "k=a; v=b"
    c["tasks"] = [{
        "id": "t1", "name": "4K任务", "enabled": True, "keywords": "4K",
        "savepath": "/影视", "latest_only": False, "pattern": "", "replace": "",
        "ignore_ext": True,
    }]
    app.save_config(c)
    # 插入两条消息，各含一个 4K 资源与一个普通资源
    msgs = [
        ("g1", 1, 1700000000000, "电影A 4K\nhttps://pan.quark.cn/s/aaaa", "u", 0),
        ("g1", 2, 1700000001000, "电影B 1080P\nhttps://pan.quark.cn/s/bbbb", "u", 0),
    ]
    with app.lock:
        for m in msgs:
            app.db.execute("INSERT OR IGNORE INTO message VALUES (?,?,?,?,?,?)", m)
        app.db.commit()
    calls = []
    class FakeClient:
        def __init__(self, cookie): calls.append(cookie)
        def parse_share_url(self, url): return qs.DriveClient.parse_share_url(url)
        def get_stoken(self, *a, **k): return "S"
        def list_share_files(self, *a, **k):
            return [{"fid": "f1", "share_fid_token": "t", "file_name": "m.mp4", "dir": 0}]
        def ensure_dir(self, p): return "D"
        def list_dir(self, p): return []
        def save_files(self, *a, **k): return "T"
        def wait_task(self, tid): return {"save_as": {"save_as_top_fids": ["n1"]}}
        def rename(self, *a, **k): return {}
    orig = core.DriveClient
    core.DriveClient = FakeClient
    try:
        r1 = app.run_tasks()
        assert r1["ok"] and r1["processed"] == 1, r1  # 只匹配 4K
        r2 = app.run_tasks()
        assert r2["processed"] == 0, r2  # 已记录不重复处理
        recs = app.task_records("t1")
        assert len(recs) == 1 and recs[0]["status"] == "ok", recs
        # latest_only 只取最新一条
        c["tasks"][0]["latest_only"] = True
        app.save_config(c)
        with app.lock:
            app.db.execute("DELETE FROM save_record")
            app.db.execute("INSERT OR IGNORE INTO message VALUES (?,?,?,?,?,?)",
                           ("g1", 3, 1700000002000, "电影C 4K\nhttps://pan.quark.cn/s/cccc", "u", 0))
            app.db.commit()
        r3 = app.run_tasks()
        assert r3["processed"] == 1, r3
        recs = app.task_records("t1")
        assert len(recs) == 1 and recs[0]["url"].endswith("cccc"), recs
    finally:
        core.DriveClient = orig
print("5. App 任务检查 / 去重 / 仅最新 OK")

# --- 5b. 任务名称作为匹配关键字 / 与关键字结合 ---
with tempfile.TemporaryDirectory() as d:
    app = core.App(d)
    c = core.default_config()
    c["cookie"] = "k=a; v=b"
    c["tasks"] = [{
        "id": "t1", "name": "蓝光", "enabled": True, "keywords": "",
        "savepath": "/影视", "latest_only": False, "pattern": "", "replace": "",
        "ignore_ext": True,
    }]
    app.save_config(c)
    now_ms = int(__import__("time").time() * 1000)
    with app.lock:
        app.db.execute("INSERT OR IGNORE INTO message VALUES (?,?,?,?,?,?)",
                       ("g1", 1, now_ms, "电影A 蓝光\nhttps://pan.quark.cn/s/aaaa", "u", 0))
        app.db.execute("INSERT OR IGNORE INTO message VALUES (?,?,?,?,?,?)",
                       ("g1", 2, now_ms + 1000, "电影B 4K\nhttps://pan.quark.cn/s/bbbb", "u", 0))
        app.db.commit()
    class FakeClient2:
        def __init__(self, cookie): pass
        def parse_share_url(self, url): return qs.DriveClient.parse_share_url(url)
        def get_stoken(self, *a, **k): return "S"
        def list_share_files(self, *a, **k): return [{"fid": "f1", "share_fid_token": "t", "file_name": "m.mp4", "dir": 0}]
        def ensure_dir(self, p): return "D"
        def list_dir(self, p): return []
        def save_files(self, *a, **k): return "T"
        def wait_task(self, tid): return {"save_as": {"save_as_top_fids": ["n1"]}}
        def rename(self, *a, **k): return {}
    orig = core.DriveClient
    core.DriveClient = FakeClient2
    try:
        r = app.run_tasks()
        recs = app.task_records("t1")
        assert len(recs) == 1 and recs[0]["url"].endswith("aaaa"), recs  # 仅按任务名"蓝光"匹配
        # 结合关键字：名称"蓝光" + 关键字"4K" → 两条都匹配
        c["tasks"][0]["keywords"] = "4K"
        app.save_config(c)
        with app.lock:
            app.db.execute("DELETE FROM save_record")
            app.db.commit()
        r = app.run_tasks()
        assert len(app.task_records("t1")) == 2, app.task_records("t1")
    finally:
        core.DriveClient = orig
print("5b. 任务名称匹配 / 与关键字结合 OK")

# --- 6. 部分更新 config 不丢 tasks ---
with tempfile.TemporaryDirectory() as d:
    app = core.App(d)
    c = core.default_config()
    c["tasks"] = [{"id": "tx", "savepath": "/a", "keywords": "4K"}]
    app.save_config(c)
    nxt = core.default_config()
    nxt["cookie"] = "new=cookie"
    nxt["tasks"] = app.get_config()["tasks"]  # 模拟 HTTP 层保留
    app.save_config(nxt)
    assert app.get_config()["tasks"][0]["id"] == "tx"
print("6. 配置保留 tasks OK")

# --- 7. 执行记录：什么时间、哪个任务、保存了哪些文件 ---
import time as _time
with tempfile.TemporaryDirectory() as d:
    app = core.App(d)
    c = core.default_config()
    c["cookie"] = "k=a; v=b"
    c["retention_days"] = 30
    c["tasks"] = [{
        "id": "t1", "name": "追更", "enabled": True, "keywords": "",
        "savepath": "/剧集", "latest_only": False, "pattern": "TV", "replace": "",
        "ignore_ext": True,
    }]
    app.save_config(c)
    now_ms = int(_time.time() * 1000)
    with app.lock:
        app.db.execute("INSERT OR IGNORE INTO message VALUES (?,?,?,?,?,?)",
                       ("g1", 1, now_ms, "追更 剧.S01E18\nhttps://pan.quark.cn/s/s18", "u", 0))
        app.db.execute("INSERT OR IGNORE INTO message VALUES (?,?,?,?,?,?)",
                       ("g1", 2, now_ms + 1000, "追更 剧.S01E19\nhttps://pan.quark.cn/s/s19", "u", 0))
        app.db.commit()
    class LogClient:
        def __init__(self, cookie): pass
        def parse_share_url(self, url): return qs.DriveClient.parse_share_url(url)
        def get_stoken(self, *a, **k): return "S"
        def list_share_files(self, pwd_id, stoken, pdir_fid="0"):
            ep = "18" if pwd_id == "s18" else "19"
            return [{"fid": "f1", "share_fid_token": "t1",
                     "file_name": f"Show.S01E{ep}.mkv", "dir": 0, "size": 100}]
        def ensure_dir(self, p): return "D"
        def list_dir(self, p): return []
        def save_files(self, *a, **k): return "T"
        def wait_task(self, tid): return {"save_as": {"save_as_top_fids": ["n1"]}}
        def rename(self, *a, **k): return {}
    orig = core.DriveClient
    core.DriveClient = LogClient
    try:
        r = app.run_tasks()
        assert r["ok"] and r["processed"] == 2, r
        logs = app.task_logs()
        assert len(logs) == 2, logs
        assert all(l["task_name"] == "追更" and l["status"] == "ok" for l in logs), logs
        assert all(l["saved_at"] > 1_000_000_000 for l in logs), logs
        names = {f["name"] for l in logs for f in l["files"]}
        origs = {f["orig"] for l in logs for f in l["files"]}
        assert names == {"S01E18.mkv", "S01E19.mkv"}, names
        assert origs == {"Show.S01E18.mkv", "Show.S01E19.mkv"}, origs
        assert len(app.task_logs("t1")) == 2 and app.task_logs("none") == []
        # 再次运行不重复处理也不重复写日志
        assert app.run_tasks()["processed"] == 0
        assert len(app.task_logs()) == 2
        # 过期日志随保留天数清理
        with app.lock:
            app.db.execute("UPDATE save_log SET saved_at=?", (int(_time.time()) - 40 * 86400,))
            app.db.commit()
        app.cleanup_old_messages()
        assert app.task_logs() == [], app.task_logs()
    finally:
        core.DriveClient = orig
print("7. 执行记录（时间/任务/保存文件/重命名/筛选/清理）OK")

# --- 8. 失败不锁死 + 重置去重记录 + 0 匹配诊断 ---
with tempfile.TemporaryDirectory() as d:
    app = core.App(d)
    c = core.default_config()
    c["cookie"] = "k=a; v=b"
    c["tasks"] = [{
        "id": "t1", "name": "沧元图", "enabled": True, "keywords": "",
        "savepath": "/来自：分享/沧元图", "latest_only": True,
        "pattern": r"^(\d+)\.mp4", "replace": r"S02E\1.mp4", "ignore_ext": True,
    }]
    app.save_config(c)
    now_ms = int(_time.time() * 1000)
    with app.lock:
        app.db.execute("INSERT OR IGNORE INTO message VALUES (?,?,?,?,?,?)",
                       ("g1", 1, now_ms, "沧元图 第17集 4K\nhttps://pan.quark.cn/s/c17", "u", 0))
        app.db.commit()
    state = {"fail": True}
    class FlakyClient:
        def __init__(self, cookie): pass
        def parse_share_url(self, url): return qs.DriveClient.parse_share_url(url)
        def get_stoken(self, *a, **k): return "S"
        def list_share_files(self, *a, **k):
            return [{"fid": "f1", "share_fid_token": "t", "file_name": "17.mp4", "dir": 0}]
        def ensure_dir(self, p): return "D"
        def list_dir(self, p): return []
        def save_files(self, *a, **k):
            if state["fail"]:
                raise qs.SaveError("临时网络错误")
            return "T"
        def wait_task(self, tid): return {"save_as": {"save_as_top_fids": ["n1"]}}
        def rename(self, *a, **k): return {}
    orig = core.DriveClient
    core.DriveClient = FlakyClient
    try:
        r = app.run_tasks()
        assert r["ok"] and r["processed"] == 0, r  # 单条失败不中止整轮
        assert app.get_status()["tasks"]["t1"]["failed"] == 1
        # 失败不应写入 save_record，否则永久不再重试
        assert app.task_records("t1") == [], app.task_records("t1")
        state["fail"] = False
        r = app.run_tasks()
        assert r["ok"] and r["processed"] == 1, r  # 修好后下一轮成功
        assert len(app.task_records("t1")) == 1, app.task_records("t1")
        # 重置去重记录后可再次处理，但执行日志保留
        n = app.reset_task_records("t1")
        assert n == 1 and app.task_records("t1") == [], (n, app.task_records("t1"))
        assert len(app.task_logs("t1")) == 2, app.task_logs("t1")
        # 诊断字段：匹配数 / 库总数 / 已处理数
        st = app.get_status()["tasks"]["t1"]
        assert st["matched"] == 1 and st["resources"] == 1 and st["done"] == 0, st
        # 0 匹配时给出可读提示
        c2 = core.default_config()
        c2["cookie"] = "k=a; v=b"
        c2["tasks"] = [dict(c["tasks"][0], id="t2", name="不存在的剧")]
        app.save_config(c2)
        app.run_tasks()
        st2 = app.get_status()["tasks"]["t2"]
        assert st2["matched"] == 0 and "未匹配到" in st2["note"], st2
        assert st2["resources"] == 1, st2
    finally:
        core.DriveClient = orig
print("8. 失败不锁死 / 重置去重记录 / 0 匹配诊断 OK")

# --- 9. 单文件夹打包分享：未开递归也应自动进入唯一文件夹 ---
class SingleDirClient(MockClient):
    def list_share_files(self, pwd_id, stoken, pdir_fid="0"):
        if pdir_fid == "0":
            return [{"fid": "wrap", "share_fid_token": "", "file_name": "沧元图 4K高码", "dir": 1}]
        if pdir_fid == "wrap":
            return [
                {"fid": "e18", "share_fid_token": "t18", "file_name": "18.mp4", "dir": 0, "size": 100},
                {"fid": "e19", "share_fid_token": "t19", "file_name": "19.mp4", "dir": 0, "size": 100},
            ]
        return []
mc = SingleDirClient([])
task = {"id": "t1", "name": "沧元图", "savepath": "/来自：分享/沧元图",
        "pattern": r"^(\d+)\.mp4", "replace": r"S02E\1.mp4", "ignore_ext": True,
        "recursive": False}
res = qs.save_resource(mc, task, {"url": "https://pan.quark.cn/s/abc123"})
assert res["saved"] == 2 and len(mc.saves) == 1, res
assert mc.renames == [("new0", "S02E18.mp4"), ("new1", "S02E19.mp4")], mc.renames

# 根目录为空时给出明确诊断
class EmptyClient(MockClient):
    def list_share_files(self, pwd_id, stoken, pdir_fid="0"):
        return []
res = qs.save_resource(EmptyClient([]), task, {"url": "https://pan.quark.cn/s/abc123"})
assert res["saved"] == 0 and "未返回任何文件" in res["note"], res
print("9. 单文件夹分享自动进入 / 空分享诊断 OK")

# --- 10. 新重命名预置（三选一 + 自定义）与补零、忽略后缀去重 ---
P1 = "{TASKNAME}.{SEASON}.{EPISODE}.{EXT}"
P2 = "{SEASON}.{EPISODE}.{EXT}"
P3 = "{EPISODE}.{EXT}"
mr = qs.RenameTemplate("沧元图")
assert mr.render("", P1, "沧元图.第2季第7集.4K.mkv") == "沧元图.S02.E07.mkv"
assert mr.render("", P2, "沧元图.第2季第7集.4K.mkv") == "S02.E07.mkv"
assert mr.render("", P3, "沧元图.第2季第7集.4K.mkv") == "E07.mkv"
# 一位补零、超过一位不补零
assert mr.render("", P1, "剧.第12季第3集.2160p.mp4") == "沧元图.S12.E03.mp4"
assert mr.render("", P1, "剧.第2季第17集.mkv") == "沧元图.S02.E17.mkv"
# 英文季集 / 中文数字 / 无季号默认 S01
assert mr.render("", P2, "Show.S02E07.1080p.mkv") == "S02.E07.mkv"
assert mr.render("", P2, "第二季第七集.mkv") == "S02.E07.mkv"
assert mr.render("", P2, "第18集.mp4") == "E18.mp4"
assert mr.render("", P2, "07.mp4") == "E07.mp4"
# 解析不出季集 → 保持原名（电影等）
assert mr.render("", P1, "Movie.2024.1080p.mp4") == "Movie.2024.1080p.mp4"

class SameStemClient(MockClient):
    def list_share_files(self, pwd_id, stoken, pdir_fid="0"):
        return [
            {"fid": "a", "share_fid_token": "ta", "file_name": "剧.S02.E07.mp4", "dir": 0, "size": 100},
            {"fid": "b", "share_fid_token": "tb", "file_name": "剧.S02.E07.mkv", "dir": 0, "size": 100},
            {"fid": "c", "share_fid_token": "tc", "file_name": "剧.S02.E08.mkv", "dir": 0, "size": 100},
        ]
mc = SameStemClient([])
res = qs.save_resource(mc, {"id": "t1", "name": "沧元图", "savepath": "/影视",
                            "pattern": "", "replace": P2}, {"url": "https://pan.quark.cn/s/x"})
assert res["saved"] == 2 and res["skipped"] == 1, res
assert {r["name"] for r in res["saved_files"]} == {"S02.E07.mp4", "S02.E08.mkv"}, res
# 前端预置与后端变量一致
html = open("server/index.html", encoding="utf-8").read()
assert P1 in html and P2 in html and P3 in html
assert "markRenameCustom" in html
assert len(re.findall(r"<option value=\"p\d\">", html)) == 3
print("10. 新重命名预置 / 补零 / 忽略后缀去重 OK")

# --- 11. 单链接 404 不阻断同任务其它链接或后续任务 ---
with tempfile.TemporaryDirectory() as d:
    app = core.App(d)
    c = core.default_config()
    c["cookie"] = "k=a; v=b"
    c["tasks"] = [
        {"id": "t1", "name": "沧元图", "enabled": True, "keywords": "", "savepath": "/影视/沧元图",
         "latest_only": True, "pattern": "", "replace": P1, "ignore_ext": True, "recursive": False},
        {"id": "t2", "name": "大主宰", "enabled": True, "keywords": "", "savepath": "/影视/大主宰",
         "latest_only": True, "pattern": "", "replace": P1, "ignore_ext": True, "recursive": False},
    ]
    app.save_config(c)
    now_ms = int(_time.time() * 1000)
    with app.lock:
        # 沧元图有 2 条匹配链接（第一条失效），大主宰有 1 条
        app.db.execute("INSERT OR IGNORE INTO message VALUES (?,?,?,?,?,?)",
                       ("g1", 1, now_ms + 1, "沧元图 第17集\nhttps://pan.quark.cn/s/badlink", "u", 0))
        app.db.execute("INSERT OR IGNORE INTO message VALUES (?,?,?,?,?,?)",
                       ("g1", 2, now_ms, "沧元图 第18集\nhttps://pan.quark.cn/s/goodlink", "u", 0))
        app.db.execute("INSERT OR IGNORE INTO message VALUES (?,?,?,?,?,?)",
                       ("g1", 3, now_ms + 2, "大主宰 第5集\nhttps://pan.quark.cn/s/otherlink", "u", 0))
        app.db.commit()
    tried = []
    class SelectiveClient:
        def __init__(self, cookie): pass
        def parse_share_url(self, url):
            tried.append(url)
            return qs.DriveClient.parse_share_url(url)
        def get_stoken(self, pwd_id, *a, **k):
            if pwd_id == "badlink":
                raise qs.SaveError("网盘接口 HTTP 404")
            return "S"
        def list_share_files(self, *a, **k):
            return [{"fid": "f1", "share_fid_token": "t", "file_name": "第18集.mp4", "dir": 0}]
        def ensure_dir(self, p): return "D"
        def list_dir(self, p): return []
        def save_files(self, *a, **k): return "T"
        def wait_task(self, tid): return {"save_as": {"save_as_top_fids": ["n1"]}}
        def rename(self, *a, **k): return {}
    orig = core.DriveClient
    core.DriveClient = SelectiveClient
    try:
        r = app.run_tasks()
        assert r["ok"] and r["processed"] == 2, r
        st1 = app.get_status()["tasks"]["t1"]
        st2 = app.get_status()["tasks"]["t2"]
        # t1：首条 badlink 404 失败，仍继续检查 goodlink 并成功；t2 也执行
        assert st1["failed"] == 1 and st1["saved"] == 1, st1
        assert "HTTP 404" in st1["note"], st1
        assert st2["saved"] == 1 and st2["failed"] == 0, st2
        assert any("badlink" in u for u in tried) and any("goodlink" in u for u in tried) \
            and any("otherlink" in u for u in tried), tried
        # 只有成功链接入去重表，失效链接下轮仍会重试
        recs = {x["url"] for x in app.task_records("t1")}
        assert "https://pan.quark.cn/s/goodlink" in recs and "https://pan.quark.cn/s/badlink" not in recs, recs
        # 确认登录态失效才中止本轮，并同步顶栏 Cookie 状态
        class AuthFailClient(SelectiveClient):
            def get_stoken(self, *a, **k):
                raise qs.AuthExpiredError("Cookie 已失效，请更新 Cookie")
        core.DriveClient = AuthFailClient
        app.reset_task_records("t1")
        app.reset_task_records("t2")
        r2 = app.run_tasks()
        assert r2["ok"] is False and "Cookie 已失效" in r2["reason"], r2
        assert app.get_status()["cookie_ok"] is False, app.get_status()
    finally:
        core.DriveClient = orig
print("11. 单链接 404 不阻断其它链接/任务 + Cookie 失效全局中止 OK")

# --- 12. 403 不误判为 Cookie 失效；仅 401 / code=31001 才确认为失效 ---
import io as _io
import urllib.error as _uerr
import urllib.request as _ureq

def http_err(code, body=b""):
    return _uerr.HTTPError("http://x", code, "err", {}, _io.BytesIO(body))

dc = qs.DriveClient("k=v")
_orig_open = _ureq.urlopen
def with_response(fn):
    _ureq.urlopen = fn
    try:
        return dc.call("GET", "/1/clouddrive/file/sort")
    finally:
        _ureq.urlopen = _orig_open

# 403（分享失效/风控/无权限）不抛 AuthExpiredError，只报 HTTP 403
for body in (b"", b'{"code":403000,"message":"share expired"}', b'{"code":401000,"message":"no permission"}'):
    try:
        with_response(lambda req, timeout=25, body=body: (_ for _ in ()).throw(http_err(403, body)))
        assert False, "should raise"
    except qs.AuthExpiredError:
        assert False, f"403 misclassified as auth expiry: {body}"
    except qs.SaveError as e:
        assert "HTTP 403" in str(e), str(e)
# 401 视为登录态失效
try:
    with_response(lambda req, timeout=25: (_ for _ in ()).throw(http_err(401, b'{"code":401}')))
    assert False, "should raise"
except qs.AuthExpiredError as e:
    assert "Cookie 已失效" in str(e), str(e)
# 200 响应体 code=31001 视为登录态失效
try:
    with_response(lambda req, timeout=25: _io.BytesIO(b'{"code":31001,"message":"login expired"}'))
    assert False, "should raise"
except qs.AuthExpiredError:
    pass
# 403 触发时不中止其它任务，且顶栏 cookie_ok 保持正常
with tempfile.TemporaryDirectory() as d:
    app = core.App(d)
    c = core.default_config()
    c["cookie"] = "k=a; v=b"
    c["tasks"] = [
        {"id": "t1", "name": "剧A", "enabled": True, "keywords": "", "savepath": "/影视/A",
         "latest_only": True, "pattern": "", "replace": P1, "ignore_ext": True, "recursive": False},
        {"id": "t2", "name": "剧B", "enabled": True, "keywords": "", "savepath": "/影视/B",
         "latest_only": True, "pattern": "", "replace": P1, "ignore_ext": True, "recursive": False},
    ]
    app.save_config(c)
    now_ms = int(_time.time() * 1000)
    with app.lock:
        app.db.execute("INSERT OR IGNORE INTO message VALUES (?,?,?,?,?,?)",
                       ("g1", 1, now_ms, "剧A 第1集\nhttps://pan.quark.cn/s/aaa", "u", 0))
        app.db.execute("INSERT OR IGNORE INTO message VALUES (?,?,?,?,?,?)",
                       ("g1", 2, now_ms + 1, "剧B 第2集\nhttps://pan.quark.cn/s/bbb", "u", 0))
        app.db.commit()
    class F403Client:
        def __init__(self, cookie): pass
        @staticmethod
        def parse_share_url(url): return qs.DriveClient.parse_share_url(url)
        def get_stoken(self, pwd_id, *a, **k):
            if pwd_id == "aaa":
                raise qs.SaveError("网盘接口 HTTP 403 code=403000：share expired")
            return "S"
        def list_share_files(self, *a, **k):
            return [{"fid": "f1", "share_fid_token": "t", "file_name": "第2集.mp4", "dir": 0}]
        def ensure_dir(self, p): return "D"
        def list_dir(self, p): return []
        def save_files(self, *a, **k): return "T"
        def wait_task(self, tid): return {"save_as": {"save_as_top_fids": ["n1"]}}
        def rename(self, *a, **k): return {}
    orig12 = core.DriveClient
    core.DriveClient = F403Client
    try:
        r = app.run_tasks()
        assert r["ok"] and r["processed"] == 1, r
        assert app.get_status()["tasks"]["t1"]["failed"] == 1
        assert "403" in app.get_status()["tasks"]["t1"]["note"]
        assert app.get_status()["tasks"]["t2"]["saved"] == 1
        assert app.get_status()["cookie_ok"] is True, "403 不应把顶栏 Cookie 标为失效"
    finally:
        core.DriveClient = orig12
print("12. 403 不误判 / 401 与 31001 确认失效 / 顶栏状态一致 OK")

# --- 13. 转存主目录与任务目录自动拼接 ---
c = core.default_config()
assert c["save_roots"] == ["/来自：分享"]
roots = ["/来自：分享", "/影视", "/备份/资料"]
t = {"id": "t1", "name": "遮天", "base_dir": "/来自：分享",
     "savepath": "/旧目录", "keywords": ""}
cfg = core.validate_config(dict(c, save_roots=roots, tasks=[t]))
assert cfg["save_roots"] == roots
assert cfg["tasks"][0]["base_dir"] == "/来自：分享"
assert cfg["tasks"][0]["savepath"] == "/来自：分享/遮天"
# 切换主目录 / 改任务名后目录自动跟随
cfg2 = core.validate_config(dict(c, save_roots=roots, tasks=[dict(t, base_dir="/影视", name="大主宰")]))
assert cfg2["tasks"][0]["savepath"] == "/影视/大主宰"
# 任务名含斜杠时收敛为单层目录，防止跳出主目录
cfg3 = core.validate_config(dict(c, save_roots=roots, tasks=[dict(t, name="A/B")]))
assert cfg3["tasks"][0]["savepath"] == "/来自：分享/A_B"
# 旧任务无 base_dir 时保留原 savepath 并推断所属主目录
legacy = {"id": "t2", "name": "仙逆", "savepath": "/来自：分享/仙逆"}
cfg4 = core.validate_config(dict(c, save_roots=roots, tasks=[legacy]))
assert cfg4["tasks"][0]["base_dir"] == "/来自：分享"
assert cfg4["tasks"][0]["savepath"] == "/来自：分享/仙逆"
# 删除仍被任务使用的主目录时后端自动补回，避免任务悬空
assert "/来自：分享" in core.validate_config(dict(c, save_roots=["/影视"], tasks=[t]))["save_roots"]
# 转存链路实际使用拼接后的目录
used_dirs = []
class RootClient(MockClient):
    def ensure_dir(self, path):
        used_dirs.append(path)
        return "NEW"
qs.save_resource(RootClient([]), cfg["tasks"][0], {"url": "https://pan.quark.cn/s/abc123"})
assert used_dirs == ["/来自：分享/遮天"], used_dirs
print("13. 转存主目录 / 任务目录自动拼接 / 旧配置兼容 OK")

# --- 14. 账号真实昵称/头像接口与缓存 ---
import io, json as _json, urllib.request as _urllib
orig_open = _urllib.urlopen
calls = []
def fake_account_open(req, timeout=None):
    calls.append(req.full_url)
    body = _json.dumps({"success": True, "data": {"nickname": "测试用户", "avatarUri": "https://avatar.example/a.png"}}).encode()
    return io.BytesIO(body)
_urllib.urlopen = fake_account_open
try:
    info = qs.get_account_info("__pus=abc; __kp=def")
    assert info == {"nickname": "测试用户", "avatar": "https://avatar.example/a.png"}, info
    assert "pan.quark.cn/account/info" in calls[-1]
    # 无 Cookie 直接报错
    try:
        qs.get_account_info("")
        assert False, "空 Cookie 应报错"
    except qs.SaveError:
        pass
    # 账号信息带缓存：同 Cookie 5 分钟内不重复请求远端
    tmpd = tempfile.mkdtemp()
    app = core.App(tmpd)
    app.save_config(dict(core.default_config(), cookie="__pus=abc; __kp=def"))
    before = len(calls)
    a1 = app.account_info()
    a2 = app.account_info()
    assert a1["ok"] and a1["nickname"] == "测试用户"
    assert a2 == a1
    assert len(calls) == before + 1, "同 Cookie 应命中缓存"
finally:
    _urllib.urlopen = orig_open
print("14. 账号真实昵称/头像接口与缓存 OK")

# --- 15. 重命名占位符（自写解析引擎）逐项校验 ---
rt = qs.RenameTemplate("项目资料")
assert rt.render("", "{YEAR}.{SXX}.{E}.{EXT}", "剧.2024.S02E17.1080p.mkv") == "2024.S02.17.mkv"
assert rt.render("", "{DATE}.{EXT}", "活动.2024.12.25.mp4") == "20241225.mp4"
assert rt.render("", "{DATE}.{EXT}", "活动20241225.mp4") == "20241225.mp4"
assert rt.render("", "{CHINESE}.{EXT}", "[组]项目资料A.2024.mp4") == "项目资料.mp4"
assert rt.render("", "{VER}.{EXT}", "示例.国语版.mkv") == "国语版.mkv"
assert rt.render("", "{PART}.{EXT}", "示例.第3集.上.mp4") == "上.mp4"
# TV 预设：可识别季集才改名，电影等原名返回
assert rt.render("TV", "", "Movie.2024.1080p.mp4") == "Movie.2024.1080p.mp4"
assert rt.render("TV", "", "剧.第3集.mp4") == "E03.mp4"
assert rt.render("TV", "", "Show.S02E17.1080p.mkv") == "S02E17.mkv"
# 未实现的占位符不留在文件名里
assert rt.render("", "{I}.{EXT}", "a.mp4") == ".mp4"
# TV 预设通过配置校验
cfg_tv = core.default_config()
cfg_tv["tasks"] = [{"id": "t5", "name": "x", "savepath": "/x", "pattern": "TV", "replace": ""}]
core.validate_config(cfg_tv)
print("15. 重命名占位符逐项校验 OK")

print("ALL PASS")
