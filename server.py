#!/usr/bin/env python3
"""
拾穗 · 采集服务 v0.1
- 接收探针上报 /ingest
- SQLite 落库（本地，不上传）
- 托管演示视频页与实时看板
- 支持 Range 请求，保证视频可拖拽（回退检测要用）

运行： python server.py [--port 8731]
"""
import argparse
import csv
import ai
import io
import json
import os
import re
import sqlite3
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

ROOT = os.path.dirname(os.path.abspath(__file__))


def _base_dir():
    """打包后 = exe 所在目录；开发时 = 源码目录。"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return ROOT


def _res_dir():
    """PyInstaller 会把 html/js 打到 _MEIPASS（onedir 下即 _internal）。"""
    return getattr(sys, "_MEIPASS", _base_dir())


BASE = _base_dir()
RES = _res_dir()
DATA_DIR = os.path.join(os.environ.get("APPDATA") or BASE, "Glean")
DB_PATH = os.path.join(DATA_DIR, "glean.db")
MEDIA_DIR = os.path.join(BASE, "media")
if not os.path.isdir(MEDIA_DIR):
    MEDIA_DIR = os.path.join(RES, "media")
PORT = 8731
VERSION = "0.3.0"
UI_PATH = os.path.join(DATA_DIR, "ui.json")
THEME = {"value": "dark"}          # auto / light / dark：看板与浮窗共用这一份


def load_ui():
    try:
        with open(UI_PATH, encoding="utf-8") as f:
            v = (json.load(f) or {}).get("theme")
        if v in ("auto", "light", "dark"):
            THEME["value"] = v
    except Exception:
        pass


def save_ui():
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(UI_PATH, "w", encoding="utf-8") as f:
            json.dump({"theme": THEME["value"]}, f)
    except Exception:
        pass

MIME = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".mp4": "video/mp4",
    ".png": "image/png",
    ".json": "application/json; charset=utf-8",
}

lock = threading.Lock()

# 浮窗点「AI 归纳」时这条视频往往还没结束、还没入库；归纳结果先按链接挂起，
# 等 /ingest 把它写进库时再回填（只放内存，丢了也无所谓，重算一次就行）
PENDING_AI = {}

LINK_WAIT = {"title": ""}      # 「等用户点复制链接」时，这条链接要回填给哪条记录

COLUMNS = [
    "session_seq", "item_id", "title", "author", "url", "kind", "source", "duration",
    "media_played", "wall_clock", "visible_seconds", "visible_ratio",
    "max_position", "completion", "loops", "avg_rate", "muted_ratio",
    "rewinds", "skipped_head", "exit_position", "union_played",
    "attention", "verdict", "bridged_seconds", "segments", "started_at", "ended_at",
    "flush_reason", "demo", "caption", "ai_summary",
    "liked", "liked_at",          # 用户是否给这条点过赞（浮窗/看板都读它）
]


def db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    os.makedirs(DATA_DIR, exist_ok=True)
    with db() as c:
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("""
            CREATE TABLE IF NOT EXISTS sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_seq INTEGER, item_id TEXT, title TEXT, author TEXT, url TEXT,
                kind TEXT, source TEXT, duration REAL, media_played REAL, wall_clock REAL,
                visible_seconds REAL, visible_ratio REAL, max_position REAL,
                completion REAL, loops INTEGER, avg_rate REAL, muted_ratio REAL,
                rewinds INTEGER, skipped_head INTEGER, exit_position REAL,
                union_played REAL, attention REAL, verdict TEXT,
                bridged_seconds REAL, segments TEXT,
                started_at TEXT, ended_at TEXT, flush_reason TEXT,
                demo INTEGER DEFAULT 0, caption TEXT, ai_summary TEXT
            )""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_ended ON sessions(ended_at)")
        for col, t in (("ai_topic", "TEXT"), ("ai_conf", "REAL"), ("ai_title", "TEXT"),
                       ("ai_summary", "TEXT"),
                       ("caption", "TEXT")):
            try:
                c.execute("ALTER TABLE sessions ADD COLUMN %s %s" % (col, t))
            except Exception:
                pass
        _migrate(c)
        ai.ensure_table(c)
        init_marks(c)
        # 动作改过名字（看清→实用工具、抄下→待学习）：老记录的 intent 就地迁过去，
        # 否则筛选、统计、图标会裂成两套名字
        try:
            for old_name, new_name in INTENT_RENAMED.items():
                c.execute("UPDATE marks SET intent = ? WHERE intent = ?", (new_name, old_name))
        except Exception:
            pass


REAL_COLS = {"duration", "media_played", "wall_clock", "visible_seconds", "visible_ratio",
             "max_position", "completion", "avg_rate", "muted_ratio", "exit_position",
             "union_played", "attention", "bridged_seconds", "liked_at"}
INT_COLS = {"session_seq", "loops", "rewinds", "skipped_head", "demo", "liked"}


MARK_KINDS = ("save", "note", "point", "drop")

# 浮窗由 app.py 托管：这里只暴露状态回调与窗口句柄
def _match_session(c, item_id, title):
    """把浮窗标记挂回对应记录，看板里点标记就能跳到详情。"""
    try:
        if item_id:
            row = c.execute("SELECT id FROM sessions WHERE item_id = ? "
                            "ORDER BY id DESC LIMIT 1", (item_id,)).fetchone()
            if row:
                return row[0]
        if title:
            row = c.execute("SELECT id FROM sessions WHERE title = ? "
                            "ORDER BY id DESC LIMIT 1", (title,)).fetchone()
            if row:
                return row[0]
    except Exception:
        pass
    return None


OVERLAY = {"state": lambda: None, "hwnd": None, "hidden": False}


def _overlay_state():
    try:
        st = OVERLAY["state"]() or {}
    except Exception:
        st = {}
    st["hidden"] = bool(OVERLAY["hidden"])
    return st


def _overlay_move(dx, dy):
    """页面改不了 OS 窗口位置，把位移交回本进程。"""
    import ctypes
    from ctypes import wintypes as wt
    hwnd = OVERLAY.get("hwnd")
    if not hwnd:
        return False
    u32 = ctypes.windll.user32
    r = wt.RECT()
    if not u32.GetWindowRect(hwnd, ctypes.byref(r)):
        return False
    u32.SetWindowPos(hwnd, 0, r.left + int(dx), r.top + int(dy), 0, 0, 0x0001 | 0x0004)
    return True


def init_marks(c):
    c.execute("""
        CREATE TABLE IF NOT EXISTS marks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT, title TEXT, author TEXT, item_id TEXT,
            duration REAL, position REAL, media REAL, gist TEXT,
            record_id INTEGER, created_at TEXT,
            intent TEXT, intent_note TEXT, due_at TEXT,
            redeemed_at TEXT, redeem_note TEXT,
            launch_cost INTEGER, resume_at REAL, dropped INTEGER DEFAULT 0
        )""")
    c.execute("CREATE INDEX IF NOT EXISTS idx_mark_created ON marks(created_at)")
    # 承诺用到的列：老库没有就补（ALTER 失败说明已经有了）
    for col, t in (("intent", "TEXT"), ("intent_note", "TEXT"), ("due_at", "TEXT"),
                   ("redeemed_at", "TEXT"), ("redeem_note", "TEXT"),
                   ("launch_cost", "INTEGER"), ("resume_at", "REAL"),
                   ("dropped", "INTEGER DEFAULT 0")):
        try:
            c.execute("ALTER TABLE marks ADD COLUMN %s %s" % (col, t))
        except Exception:
            pass


# ---------- 兑现（承诺） ----------
INTENT_KINDS = ("实用工具", "实用技巧", "待学习", "好物购入", "试一次", "跑通", "只看过")
# 旧名字 → 新名字：库里已有的记录在 init_db 里迁过来，统计和筛选才不会裂成两套
INTENT_RENAMED = {"看清": "实用工具", "抄下": "待学习"}
INTENT_BUDGET = {"实用工具": "记下它能干什么、什么时候用", "实用技巧": "记下这个技巧，哪天用上",
                 "待学习": "记下要学的点，排进学习时间", "好物购入": "记下它值不值、要不要买",
                 "试一次": "今天就找机会用一次", "跑通": "15 分钟内跑起来一次"}


def _hhmmss():
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def due_for(scope):
    """scope: tonight(今晚 22:00) / weekend(本周六 10:00) / none"""
    import datetime
    now = datetime.datetime.now()
    if scope == "tonight":
        d = now.replace(hour=22, minute=0, second=0, microsecond=0)
        if d <= now:
            d = now + datetime.timedelta(minutes=2)
        return d.strftime("%Y-%m-%dT%H:%M:%S")
    if scope == "nextweek":
        days = (0 - now.weekday()) % 7 or 7        # 下周一
        d = (now + datetime.timedelta(days=days)).replace(hour=10, minute=0, second=0, microsecond=0)
        return d.strftime("%Y-%m-%dT%H:%M:%S")
    if scope == "weekend":
        days = (5 - now.weekday()) % 7          # 周六
        d = (now + datetime.timedelta(days=days)).replace(hour=10, minute=0, second=0, microsecond=0)
        if d <= now:
            d += datetime.timedelta(days=7)
        return d.strftime("%Y-%m-%dT%H:%M:%S")
    return None


COST_HIGH = ("gpu", "cuda", "docker-compose", "数据集", "训练", "fine-tune", "api key", "付费",
             "显卡", "显存", "部署到云", "k8s", "kubernetes")
COST_MID = ("docker", "npm", "yarn", "pnpm", "pip", "conda", "node ", "python ", "venv",
            "环境变量", "postgres", "mysql", "redis", "mongo", "编译", "cmake", "rust", "go build")
COST_LOW = ("npx", "单文件", "single-file", "clone 即用", "curl ", "pip install", "二进制", "免安装")


def guess_launch_cost(title="", note="", caption_text=""):
    """0 低 / 1 中 / 2 高。只看标题与说明文字，判不准就按「低」——宁可让人先跑一下。"""
    hay = (" ".join([title or "", note or "", caption_text or ""])).lower()
    if any(k in hay for k in COST_HIGH):
        return 2
    if any(k in hay for k in COST_MID):
        return 1
    return 0


def create_commit(b):
    """浮窗「存下」= 一条承诺：动作 + 一句话 + 期限。"""
    intent = (b.get("intent") or "").strip()
    if intent not in INTENT_KINDS:
        intent = "实用工具"
    due = due_for((b.get("scope") or "tonight").strip())
    now = _hhmmss()
    with lock, db() as c:
        rid = _match_session(c, b.get("item_id"), b.get("title"))
        c.execute(
            "INSERT INTO marks (kind, title, author, item_id, duration, position, media, gist, "
            "record_id, created_at, intent, intent_note, due_at, launch_cost, resume_at) "
            "VALUES ('commit',?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (b.get("title"), b.get("author"), b.get("item_id"), b.get("duration"),
             b.get("position"), b.get("media"), (b.get("note") or "").strip() or None,
             rid, now, intent, (b.get("note") or "").strip() or None, due,
             (b.get("launch_cost") if b.get("launch_cost") is not None
              else guess_launch_cost(b.get("title"), b.get("note"), b.get("caption_text"))),
             b.get("resume_at")))
        mid = c.execute("SELECT last_insert_rowid()").fetchone()[0]
    return {"id": mid, "intent": intent, "due_at": due}


def _week_bounds(offset_weeks=0):
    import datetime
    today = datetime.date.today()
    monday = today - datetime.timedelta(days=today.weekday()) + datetime.timedelta(weeks=offset_weeks)
    start = datetime.datetime.combine(monday, datetime.time.min).strftime("%Y-%m-%dT%H:%M:%S")
    end = datetime.datetime.combine(monday + datetime.timedelta(days=6),
                                    datetime.time.max).strftime("%Y-%m-%dT%H:%M:%S")
    return start, end


def fetch_commits(scope="today", limit=40):
    """scope: today(今晚) / week(本周) / backlog(全部未兑现) / expired(遗憾墙) / done(已兑现)"""
    now = _hhmmss()
    import datetime
    expired_before = (datetime.datetime.now() - datetime.timedelta(days=14)).strftime("%Y-%m-%dT%H:%M:%S")
    where = ["kind = 'commit'", "dropped = 0"]
    args = []
    if scope == "done":
        where.append("redeemed_at IS NOT NULL")
    else:
        where.append("redeemed_at IS NULL")
        if scope == "expired":
            where.append("due_at IS NOT NULL AND due_at < ?")
            args.append(expired_before)
        elif scope == "backlog":
            where.append("due_at IS NOT NULL")
        elif scope == "week":
            start, end = _week_bounds()
            where.append("created_at >= ? AND created_at <= ? AND due_at IS NOT NULL")
            args.extend([start, end])
        else:                                   # today：到期了、但还没老到进遗憾墙
            where.append("due_at IS NOT NULL AND due_at <= ? AND due_at >= ?")
            args.extend([time.strftime("%Y-%m-%d") + "T23:59:59", expired_before])
    q = ("SELECT id, kind, title, author, item_id, record_id, intent, intent_note, due_at, "
         "created_at, redeemed_at, redeem_note, launch_cost, resume_at, position, media, duration "
         "FROM marks WHERE " + " AND ".join(where) +
         " ORDER BY COALESCE(due_at, created_at) ASC LIMIT ?")
    args.append(limit)
    with db() as c:
        rows = [dict(r) for r in c.execute(q, args)]
    for r in rows:
        if r.get("due_at") and r["due_at"] < expired_before:
            r["expired"] = 1
    return rows


def redeem_stats():
    """北极星：7 日兑现率。另给本周存入/兑现/过期，以及各动作的兑现率。"""
    import datetime
    now = datetime.datetime.now()
    d7 = (now - datetime.timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%S")
    wstart, _ = _week_bounds()
    exp = (now - datetime.timedelta(days=14)).strftime("%Y-%m-%dT%H:%M:%S")
    with db() as c:
        stored7 = c.execute("SELECT COUNT(*) FROM marks WHERE kind='commit' AND created_at >= ?", (d7,)).fetchone()[0]
        done7 = c.execute("SELECT COUNT(*) FROM marks WHERE kind='commit' AND redeemed_at >= ?", (d7,)).fetchone()[0]
        pending = c.execute("SELECT COUNT(*) FROM marks WHERE kind='commit' AND dropped=0 "
                            "AND redeemed_at IS NULL AND due_at IS NOT NULL AND due_at < ?", (exp,)).fetchone()[0]
        wstored = c.execute("SELECT COUNT(*) FROM marks WHERE kind='commit' AND created_at >= ?", (wstart,)).fetchone()[0]
        wdone = c.execute("SELECT COUNT(*) FROM marks WHERE kind='commit' AND redeemed_at >= ?", (wstart,)).fetchone()[0]
        by_intent = {}
        for intent, total, done in c.execute(
                "SELECT intent, COUNT(*), SUM(CASE WHEN redeemed_at IS NOT NULL THEN 1 ELSE 0 END) "
                "FROM marks WHERE kind='commit' GROUP BY intent"):
            by_intent[intent] = {"total": total, "done": done or 0}
    return {
        "rate7": round(done7 / stored7 * 100) if stored7 else 0,
        "stored7": stored7, "done7": done7,
        "week_stored": wstored, "week_done": wdone,
        "expired": pending,
        "by_intent": by_intent,
    }


def _period_range(period, anchor):
    """返回 [start_date, end_date]（含两端）。周一为一周起点。"""
    from datetime import date, timedelta
    d = date.fromisoformat(anchor) if anchor else date.today()
    if period == "week":
        start = d - timedelta(days=d.weekday())
        return start, start + timedelta(days=6)
    if period == "month":
        start = d.replace(day=1)
        nxt = (start + timedelta(days=32)).replace(day=1)
        return start, nxt - timedelta(days=1)
    return d, d


def _prev_range(period, start, end):
    from datetime import timedelta
    span = (end - start).days + 1
    return start - timedelta(days=span), start - timedelta(days=1)


DUR_BUCKETS = ((0, 30, "<30s"), (30, 120, "30s–2m"), (120, 300, "2–5m"), (300, 1e9, ">5m"))


def _bucket(d):
    if not d:
        return "无时长"
    for lo, hi, name in DUR_BUCKETS:
        if lo <= d < hi:
            return name
    return "无时长"


def build_report(period="day", anchor=None):
    """按周期聚合。全部在 Python 侧算，记录量级（千级）完全够用。"""
    from datetime import date
    start, end = _period_range(period, anchor)
    ps, pe = _prev_range(period, start, end)
    with db() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT id, title, author, duration, media_played, completion, verdict, "
            "attention, ended_at, ai_topic, ai_topic_ver, source, "
            "CAST(COALESCE(liked, 0) AS INTEGER) AS liked, "
            "CAST(COALESCE(liked_at, 0) AS REAL) AS liked_at FROM sessions "
            "WHERE ended_at >= ? AND ended_at <= ?",
            (start.isoformat(), end.isoformat() + "T23:59:59"))]
        prev = [dict(r) for r in c.execute(
            "SELECT media_played, verdict FROM sessions "
            "WHERE ended_at >= ? AND ended_at <= ?",
            (ps.isoformat(), pe.isoformat() + "T23:59:59"))]
        marks = [dict(r) for r in c.execute(
            "SELECT id, kind, title, author, gist, position, duration, record_id, created_at FROM marks "
            "WHERE created_at >= ? AND created_at <= ? ORDER BY created_at DESC",
            (start.isoformat(), end.isoformat() + "T23:59:59"))]

    total = len(rows)
    media = sum(r["media_played"] or 0 for r in rows)
    verdicts = {k: sum(1 for r in rows if r["verdict"] == k)
                for k in ("high", "mid", "weak", "skipped")}
    verdicts_media = {k: round(sum((r["media_played"] or 0) for r in rows
                                   if r["verdict"] == k), 1)
                      for k in ("high", "mid", "weak", "skipped")}
    eff = verdicts["high"] + verdicts["mid"]

    by_day, by_hour, by_topic, by_bucket = {}, {}, {}, {}
    stale = 0
    liked_count = 0
    liked_eff = 0
    liked_media = 0.0
    like_when = {}
    by_like_topic = {}
    for r in rows:
        day = (r["ended_at"] or "")[:10]
        by_day.setdefault(day, {"count": 0, "media": 0.0})
        by_day[day]["count"] += 1
        by_day[day]["media"] += r["media_played"] or 0
        if period == "day" and len(r["ended_at"] or "") >= 13:
            h = int(r["ended_at"][11:13])
            by_hour.setdefault(h, {"count": 0, "media": 0.0})
            by_hour[h]["count"] += 1
            by_hour[h]["media"] += r["media_played"] or 0
        t = r.get("ai_topic")
        # 标题是乱码的行永远送不进模型：既不算进主题榜，也不算进「未归类」，
        # 否则那个数字永远归不了零，看着像系统坏了
        usable = bool(ai.usable_title(r.get("title") or ""))
        if t or usable:
            if not t:
                t = "__none__"                     # 没归类的单独计，不混进主题榜
            elif usable and (r.get("ai_topic_ver") or 0) < ai.TOPIC_VER:
                stale += 1                         # 按旧清单归的：还留着做参考，但要提示重算
            by_topic.setdefault(t, {"count": 0, "media": 0.0})
            by_topic[t]["count"] += 1
            by_topic[t]["media"] += r["media_played"] or 0
        b = _bucket(r["duration"])
        # 点赞：不看「点赞数」而看「点赞率」和「什么时候点的」——
        # 前者说明内容对得上人，后者说明是哪一段打动人（开头就点 vs 看完才点）
        if r.get("liked"):
            liked_count += 1
            liked_media += r["media_played"] or 0
            lt = r.get("liked_at")
            d0 = r["duration"] or 0
            if lt is not None and d0 > 0:
                frac = max(0.0, min(1.0, float(lt) / float(d0)))
                seg = ("开头" if frac < 0.25 else "前段" if frac < 0.5
                       else "后段" if frac < 0.75 else "结尾")
                like_when[seg] = like_when.get(seg, 0) + 1
            if t and t != "__none__":
                by_like_topic[t] = by_like_topic.get(t, 0) + 1
            if r["verdict"] in ("high", "mid"):
                liked_eff += 1
        by_bucket.setdefault(b, {"count": 0, "media": 0.0, "completion": []})
        by_bucket[b]["count"] += 1
        by_bucket[b]["media"] += r["media_played"] or 0
        if r["duration"]:
            by_bucket[b]["completion"].append(r["completion"] or 0)

    for v in by_bucket.values():
        cs = v.pop("completion")
        v["avg_completion"] = round(sum(cs) / len(cs), 3) if cs else 0

    # 「值得回看」不能出现 OCR 垃圾标题，否则这一栏没有意义
    top = sorted([r for r in rows
                  if (r["media_played"] or 0) >= 10 and ai.display_title_ok(r.get("title"))],
                 key=lambda r: -(r["attention"] or 0))[:5]
    prev_media = sum(r["media_played"] or 0 for r in prev)

    def pct(a, b):
        return round(a / b * 100, 1) if b else 0

    return {
        "period": period,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "range": {"start": start.isoformat(), "end": end.isoformat()},
        "prev": {"start": ps.isoformat(), "end": pe.isoformat(),
                 "count": len(prev), "media": round(prev_media, 1)},
        "summary": {
            "count": total,
            "media": round(media, 1),
            "effective": eff,
            "effective_pct": pct(eff, total),
            "high": verdicts["high"],
            "avg_completion": round(
                sum((r["completion"] or 0) for r in rows if r["duration"]) /
                max(1, sum(1 for r in rows if r["duration"])), 3),
            "marks": {k: sum(1 for m in marks if m["kind"] == k) for k in MARK_KINDS},
        },
        "verdicts": verdicts,
        "verdicts_media": verdicts_media,
        "by_day": [dict(date=k, **v) for k, v in sorted(by_day.items())],
        "by_hour": [dict(hour=k, **v) for k, v in sorted(by_hour.items())],
        "topics": sorted([dict(topic=k, **v) for k, v in by_topic.items() if k != "__none__"],
                         key=lambda x: -x["media"])[:8],
        "likes": {
            "count": liked_count,
            "rate": pct(liked_count, eff),          # 占「有效观看」的比例，比占全部更诚实
            "eff": liked_eff,
            "media": round(liked_media, 1),
            "when": like_when,
            "by_topic": sorted([dict(topic=k, n=v) for k, v in by_like_topic.items()],
                               key=lambda x: -x["n"])[:6],
        },
        "unanalyzed": by_topic.get("__none__", {}).get("count", 0),
        "stale": stale,                       # 仍按旧主题清单归的条数（点「分析所有」重算）
        "buckets": sorted([dict(bucket=k, **v) for k, v in by_bucket.items()],
                          key=lambda x: -x["count"]),
        "top_records": top,
        "marks": marks[:20],
    }


def _migrate(c):
    """老版本数据库缺列时自动补上，避免升级时 INSERT 静默失败"""
    have = {r[1] for r in c.execute("PRAGMA table_info(sessions)")}
    for col in COLUMNS:
        if col in have:
            continue
        t = "REAL" if col in REAL_COLS else ("INTEGER" if col in INT_COLS else "TEXT")
        try:
            c.execute("ALTER TABLE sessions ADD COLUMN %s %s" % (col, t))
        except Exception:
            pass
        _migrate(c)


MARK_KINDS = ("save", "note", "point", "drop")

# 浮窗由 app.py 托管：这里只暴露状态回调与窗口句柄
OVERLAY = {"state": lambda: None, "hwnd": None, "hidden": False}


def _overlay_state():
    try:
        st = OVERLAY["state"]() or {}
    except Exception:
        st = {}
    st["hidden"] = bool(OVERLAY["hidden"])
    return st


def _overlay_move(dx, dy):
    """页面改不了 OS 窗口位置，把位移交回本进程。"""
    import ctypes
    from ctypes import wintypes as wt
    hwnd = OVERLAY.get("hwnd")
    if not hwnd:
        return False
    u32 = ctypes.windll.user32
    r = wt.RECT()
    if not u32.GetWindowRect(hwnd, ctypes.byref(r)):
        return False
    u32.SetWindowPos(hwnd, 0, r.left + int(dx), r.top + int(dy), 0, 0, 0x0001 | 0x0004)
    return True


def init_marks(c):
    c.execute("""
        CREATE TABLE IF NOT EXISTS marks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT, title TEXT, author TEXT, item_id TEXT,
            duration REAL, position REAL, media REAL, gist TEXT,
            record_id INTEGER, created_at TEXT,
            intent TEXT, intent_note TEXT, due_at TEXT,
            redeemed_at TEXT, redeem_note TEXT,
            launch_cost INTEGER, resume_at REAL, dropped INTEGER DEFAULT 0
        )""")
    c.execute("CREATE INDEX IF NOT EXISTS idx_mark_created ON marks(created_at)")
    # 承诺用到的列：老库没有就补（ALTER 失败说明已经有了）
    for col, t in (("intent", "TEXT"), ("intent_note", "TEXT"), ("due_at", "TEXT"),
                   ("redeemed_at", "TEXT"), ("redeem_note", "TEXT"),
                   ("launch_cost", "INTEGER"), ("resume_at", "REAL"),
                   ("dropped", "INTEGER DEFAULT 0")):
        try:
            c.execute("ALTER TABLE marks ADD COLUMN %s %s" % (col, t))
        except Exception:
            pass


def _period_range(period, anchor):
    """返回 [start_date, end_date]（含两端）。周一为一周起点。"""
    from datetime import date, timedelta
    d = date.fromisoformat(anchor) if anchor else date.today()
    if period == "week":
        start = d - timedelta(days=d.weekday())
        return start, start + timedelta(days=6)
    if period == "month":
        start = d.replace(day=1)
        nxt = (start + timedelta(days=32)).replace(day=1)
        return start, nxt - timedelta(days=1)
    return d, d


def _prev_range(period, start, end):
    from datetime import timedelta
    span = (end - start).days + 1
    return start - timedelta(days=span), start - timedelta(days=1)


DUR_BUCKETS = ((0, 30, "<30s"), (30, 120, "30s–2m"), (120, 300, "2–5m"), (300, 1e9, ">5m"))


def _bucket(d):
    if not d:
        return "无时长"
    for lo, hi, name in DUR_BUCKETS:
        if lo <= d < hi:
            return name
    return "无时长"


def build_report(period="day", anchor=None):
    """按周期聚合。全部在 Python 侧算，记录量级（千级）完全够用。"""
    from datetime import date
    start, end = _period_range(period, anchor)
    ps, pe = _prev_range(period, start, end)
    with db() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT id, title, author, duration, media_played, completion, verdict, "
            "attention, ended_at, ai_topic, ai_topic_ver, source, "
            "CAST(COALESCE(liked, 0) AS INTEGER) AS liked, "
            "CAST(COALESCE(liked_at, 0) AS REAL) AS liked_at FROM sessions "
            "WHERE ended_at >= ? AND ended_at <= ?",
            (start.isoformat(), end.isoformat() + "T23:59:59"))]
        prev = [dict(r) for r in c.execute(
            "SELECT media_played, verdict FROM sessions "
            "WHERE ended_at >= ? AND ended_at <= ?",
            (ps.isoformat(), pe.isoformat() + "T23:59:59"))]
        marks = [dict(r) for r in c.execute(
            "SELECT id, kind, title, author, gist, position, duration, record_id, created_at FROM marks "
            "WHERE created_at >= ? AND created_at <= ? ORDER BY created_at DESC",
            (start.isoformat(), end.isoformat() + "T23:59:59"))]

    total = len(rows)
    media = sum(r["media_played"] or 0 for r in rows)
    verdicts = {k: sum(1 for r in rows if r["verdict"] == k)
                for k in ("high", "mid", "weak", "skipped")}
    verdicts_media = {k: round(sum((r["media_played"] or 0) for r in rows
                                   if r["verdict"] == k), 1)
                      for k in ("high", "mid", "weak", "skipped")}
    eff = verdicts["high"] + verdicts["mid"]

    by_day, by_hour, by_topic, by_bucket = {}, {}, {}, {}
    stale = 0
    liked_count = 0
    liked_eff = 0
    liked_media = 0.0
    like_when = {}
    by_like_topic = {}
    for r in rows:
        day = (r["ended_at"] or "")[:10]
        by_day.setdefault(day, {"count": 0, "media": 0.0})
        by_day[day]["count"] += 1
        by_day[day]["media"] += r["media_played"] or 0
        if period == "day" and len(r["ended_at"] or "") >= 13:
            h = int(r["ended_at"][11:13])
            by_hour.setdefault(h, {"count": 0, "media": 0.0})
            by_hour[h]["count"] += 1
            by_hour[h]["media"] += r["media_played"] or 0
        t = r.get("ai_topic")
        usable = bool(ai.usable_title(r.get("title") or ""))
        if t or usable:
            if not t:
                t = "__none__"
            elif usable and (r.get("ai_topic_ver") or 0) < ai.TOPIC_VER:
                stale += 1
            by_topic.setdefault(t, {"count": 0, "media": 0.0})
            by_topic[t]["count"] += 1
            by_topic[t]["media"] += r["media_played"] or 0
        b = _bucket(r["duration"])
        # 点赞：不看「点赞数」而看「点赞率」和「什么时候点的」——
        # 前者说明内容对得上人，后者说明是哪一段打动人（开头就点 vs 看完才点）
        if r.get("liked"):
            liked_count += 1
            liked_media += r["media_played"] or 0
            lt = r.get("liked_at")
            d0 = r["duration"] or 0
            if lt is not None and d0 > 0:
                frac = max(0.0, min(1.0, float(lt) / float(d0)))
                seg = ("开头" if frac < 0.25 else "前段" if frac < 0.5
                       else "后段" if frac < 0.75 else "结尾")
                like_when[seg] = like_when.get(seg, 0) + 1
            if t and t != "__none__":
                by_like_topic[t] = by_like_topic.get(t, 0) + 1
            if r["verdict"] in ("high", "mid"):
                liked_eff += 1
        by_bucket.setdefault(b, {"count": 0, "media": 0.0, "completion": []})
        by_bucket[b]["count"] += 1
        by_bucket[b]["media"] += r["media_played"] or 0
        if r["duration"]:
            by_bucket[b]["completion"].append(r["completion"] or 0)

    for v in by_bucket.values():
        cs = v.pop("completion")
        v["avg_completion"] = round(sum(cs) / len(cs), 3) if cs else 0

    # 「值得回看」不能出现 OCR 垃圾标题，否则这一栏没有意义
    top = sorted([r for r in rows
                  if (r["media_played"] or 0) >= 10 and ai.display_title_ok(r.get("title"))],
                 key=lambda r: -(r["attention"] or 0))[:5]
    prev_media = sum(r["media_played"] or 0 for r in prev)

    def pct(a, b):
        return round(a / b * 100, 1) if b else 0

    return {
        "period": period,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "range": {"start": start.isoformat(), "end": end.isoformat()},
        "prev": {"start": ps.isoformat(), "end": pe.isoformat(),
                 "count": len(prev), "media": round(prev_media, 1)},
        "summary": {
            "count": total,
            "media": round(media, 1),
            "effective": eff,
            "effective_pct": pct(eff, total),
            "high": verdicts["high"],
            "avg_completion": round(
                sum((r["completion"] or 0) for r in rows if r["duration"]) /
                max(1, sum(1 for r in rows if r["duration"])), 3),
            "marks": {k: sum(1 for m in marks if m["kind"] == k) for k in MARK_KINDS},
        },
        "verdicts": verdicts,
        "verdicts_media": verdicts_media,
        "by_day": [dict(date=k, **v) for k, v in sorted(by_day.items())],
        "by_hour": [dict(hour=k, **v) for k, v in sorted(by_hour.items())],
        "topics": sorted([dict(topic=k, **v) for k, v in by_topic.items() if k != "__none__"],
                         key=lambda x: -x["media"])[:8],
        "likes": {
            "count": liked_count,
            "rate": pct(liked_count, eff),          # 占「有效观看」的比例，比占全部更诚实
            "eff": liked_eff,
            "media": round(liked_media, 1),
            "when": like_when,
            "by_topic": sorted([dict(topic=k, n=v) for k, v in by_like_topic.items()],
                               key=lambda x: -x["n"])[:6],
        },
        "unanalyzed": by_topic.get("__none__", {}).get("count", 0),
        "stale": stale,                       # 仍按旧主题清单归的条数（点「分析所有」重算）
        "buckets": sorted([dict(bucket=k, **v) for k, v in by_bucket.items()],
                          key=lambda x: -x["count"]),
        "top_records": top,
        "marks": marks[:20],
    }


def _migrate(c):
    """老版本数据库缺列时自动补上，避免升级时 INSERT 静默失败"""
    have = {r[1] for r in c.execute("PRAGMA table_info(sessions)")}
    for col in COLUMNS:
        if col in have:
            continue
        t = "REAL" if col in REAL_COLS else ("INTEGER" if col in INT_COLS else "TEXT")
        try:
            c.execute("ALTER TABLE sessions ADD COLUMN %s %s" % (col, t))
        except Exception:
            pass


def insert_records(records):
    if not records:
        return 0
    rows = []
    for r in records:
        row = {}
        for k in COLUMNS:
            v = r.get(k)
            if k == "segments":
                v = json.dumps(v, ensure_ascii=False) if v is not None else "[]"
            if k == "demo" and v is None:
                v = 0
            row[k] = v
        rows.append(tuple(row.get(k) for k in COLUMNS))
    with lock, db() as c:
        c.executemany(
            "INSERT INTO sessions (%s) VALUES (%s)" % (",".join(COLUMNS), ",".join("?" * len(COLUMNS))),
            rows,
        )
        # 边看边记的标记当时还没有记录行（视频没结束不入库），这里补上关联
        for r in records:
            title = r.get("title")
            item = r.get("item_id")
            if not title:
                continue
            row = c.execute("SELECT id FROM sessions WHERE title = ? ORDER BY id DESC LIMIT 1",
                            (title,)).fetchone()
            if not row:
                continue
            c.execute("UPDATE marks SET record_id = ? WHERE record_id IS NULL "
                      "AND (title = ? OR (? <> '' AND item_id = ?))",
                      (row[0], title, item or "", item or ""))
        # 浮窗里点「AI 归纳」时这条还没结束、还没入库，归纳结果先挂在链接上等着；
        # 现在记录落地了，把它回填上去，看板里就能直接看到归纳和链接
        for r in records:
            u = (r.get("url") or "").strip()
            if not u or u not in PENDING_AI:
                continue
            c.execute("UPDATE sessions SET ai_summary = ? WHERE url = ? AND COALESCE(ai_summary,'') = ''",
                      (json.dumps(PENDING_AI.pop(u), ensure_ascii=False), u))
    return len(rows)


def fetch_summaries(limit=30):
    """归纳成果：已经算过 AI 归纳的记录，按时间倒序。对话框里的「成果」列表和提问的上下文都用它。"""
    out = []
    with db() as c:
        rows = c.execute(
            "SELECT id, title, author, url, duration, started_at, ai_summary "
            "FROM sessions WHERE COALESCE(ai_summary,'') <> '' ORDER BY id DESC LIMIT ?",
            (limit,)).fetchall()
    for r in rows:
        d = dict(r)
        try:
            s = json.loads(d.pop("ai_summary") or "{}")
        except Exception:
            s = {}
        if not isinstance(s, dict) or not s.get("summary"):
            continue
        s.pop("model", None)
        s.pop("at_record", None)
        out.append(dict(d, summary=s))
    return out


def fetch_records(limit=120, verdict=None):
    q = "SELECT * FROM sessions"
    args = []
    if verdict and verdict != "all":
        q += " WHERE verdict = ?"
        args.append(verdict)
    q += " ORDER BY id DESC LIMIT ?"
    args.append(limit)
    with db() as c:
        rows = [dict(r) for r in c.execute(q, args)]
    for r in rows:
        try:
            r["segments"] = json.loads(r["segments"] or "[]")
        except Exception:
            r["segments"] = []
        r["liked"] = int(r.get("liked") or 0)      # 老库里是 TEXT '0'/'1'，统一成数字
        r["liked_at"] = float(r.get("liked_at") or 0) or None
        r.pop("caption", None)          # 列表不带整块文字，详情接口再取
        r.pop("ai_summary", None)
    return rows


def fetch_record(rid):
    with db() as c:
        row = c.execute("SELECT * FROM sessions WHERE id = ?", (rid,)).fetchone()
    if not row:
        return None
    r = dict(row)
    try:
        r["segments"] = json.loads(r["segments"] or "[]")
    except Exception:
        r["segments"] = []
    try:
        r["caption"] = json.loads(r.get("caption") or "null")
    except Exception:
        r["caption"] = None
    try:
        r["summary"] = json.loads(r.get("ai_summary") or "null")
    except Exception:
        r["summary"] = None
    # 这条视频上的承诺（最近一条未放弃的）
    with db() as c:
        cm = c.execute("SELECT id, intent, intent_note, due_at, redeemed_at, redeem_note, launch_cost, "
                       "resume_at FROM marks WHERE kind='commit' AND dropped=0 "
                       "AND (record_id = ? OR (title IS NOT NULL AND title = ?)) "
                       "ORDER BY id DESC LIMIT 1", (r.get("id"), r.get("title"))).fetchone()
    r["commit"] = dict(cm) if cm else None
    return r


def stats():
    with db() as c:
        total = c.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
        high = c.execute("SELECT COUNT(*) FROM sessions WHERE verdict='high'").fetchone()[0]
        eff = c.execute("SELECT COUNT(*) FROM sessions WHERE verdict IN ('high','mid')").fetchone()[0]
        avg_c = c.execute("SELECT AVG(completion) FROM sessions WHERE verdict IN ('high','mid')").fetchone()[0] or 0
        media = c.execute("SELECT SUM(media_played) FROM sessions").fetchone()[0] or 0
        last = c.execute("SELECT ended_at FROM sessions ORDER BY id DESC LIMIT 1").fetchone()
    return {
        "total": total, "high": high, "effective": eff,
        "avg_completion": round(avg_c * 100),
        "media_seconds": round(media),
        "last_at": last[0] if last else None,
    }


# ---------------- 示例数据 ----------------
SEED = [
    dict(item_id="7312", title="沉没成本不该进入当前决策，只看边际", author="思维实验室", duration=58,
         media_played=55.2, wall_clock=57.1, visible_seconds=56.0, visible_ratio=0.98,
         max_position=57.4, completion=0.99, loops=0, avg_rate=1.0, rewinds=1,
         attention=0.87, verdict="high", segments=[[0, 57.4]]),
    dict(item_id="7313", title="三个提问，让周会缩短一半", author="职场方法论", duration=82,
         media_played=79.6, wall_clock=80.2, visible_seconds=79.1, visible_ratio=0.99,
         max_position=81.2, completion=0.99, loops=1, avg_rate=1.0, rewinds=2,
         attention=0.9, verdict="high", segments=[[0, 30], [27.4, 81.2]]),
    dict(item_id="7314", title="复利效应：为什么前十年看不出差别", author="钱的逻辑", duration=126,
         media_played=61.3, wall_clock=63.0, visible_seconds=61.5, visible_ratio=0.98,
         max_position=62.8, completion=0.5, loops=0, avg_rate=1.5, rewinds=0,
         attention=0.56, verdict="mid", segments=[[0, 62.8]]),
    dict(item_id="7315", title="用「最小可交付」替代完美计划", author="产品笔记", duration=47,
         media_played=44.1, wall_clock=45.0, visible_seconds=44.2, visible_ratio=0.98,
         max_position=45.9, completion=0.98, loops=0, avg_rate=1.0, rewinds=0,
         attention=0.79, verdict="high", segments=[[0, 45.9]]),
    dict(item_id="7316", title="三分钟看懂财报里的现金流", author="财报说", duration=185,
         media_played=38.5, wall_clock=96.0, visible_seconds=41.0, visible_ratio=0.43,
         max_position=39.2, completion=0.21, loops=0, avg_rate=1.0, rewinds=0,
         attention=0.3, verdict="weak", segments=[[0, 39.2]]),
    dict(item_id="7317", title="沙雕动画：当你的猫学会了开门", author="猫猫观察日记", duration=15,
         media_played=2.1, wall_clock=2.4, visible_seconds=2.3, visible_ratio=0.96,
         max_position=2.1, completion=0.14, loops=0, avg_rate=1.0, rewinds=0,
         attention=0.12, verdict="skipped", segments=[[0, 2.1]]),
    dict(item_id="7318", title="睡前 4-7-8 呼吸法，实测入睡快了 12 分钟", author="睡眠研究所", duration=64,
         media_played=15.8, wall_clock=17.2, visible_seconds=16.0, visible_ratio=0.93,
         max_position=16.2, completion=0.25, loops=0, avg_rate=2.0, rewinds=0,
         attention=0.41, verdict="mid", segments=[[0, 16.2]]),
]


def seed():
    now = datetime.now(timezone.utc)
    recs = []
    for i, s in enumerate(SEED):
        r = dict(s)
        r.update({
            "session_seq": 9000 + i,
            "url": "https://www.douyin.com/video/%s" % s["item_id"],
            "kind": "video",
            "muted_ratio": 0.0,
            "skipped_head": 0,
            "exit_position": s["max_position"],
            "union_played": s["media_played"],
            "started_at": (now - timedelta(minutes=12 * (len(SEED) - i))).isoformat(),
            "ended_at": (now - timedelta(minutes=12 * (len(SEED) - i) - 1)).isoformat(),
            "flush_reason": "switch",
            "demo": 1,
        })
        recs.append(r)
    return insert_records(recs)


_FAVICON = {}


def favicon_bytes(size=64):
    """看板在浏览器 app 模式下运行，窗口图标取的是页面 favicon。
    没有 favicon 时 Chrome 会显示一个线框地球占位图 —— 这就是之前那个图标的来源。"""
    if size in _FAVICON:
        return _FAVICON[size]
    try:
        import io
        import branding
        buf = io.BytesIO()
        branding.draw_icon(size).save(buf, "PNG")
        _FAVICON[size] = buf.getvalue()
    except Exception:
        _FAVICON[size] = b""
    return _FAVICON[size]


class Handler(BaseHTTPRequestHandler):
    server_version = "glean/0.1"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        # 打包成无控制台程序后 sys.stderr 可能是 None，必须保护
        try:
            if args and "/ingest" in str(args[0]) and sys.stderr:
                sys.stderr.write("  <- ingest %s\n" % (args[0],))
        except Exception:
            pass
        return

    # ---------- helpers ----------
    def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False)
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _file(self, path):
        if not os.path.isfile(path):
            return self._send(404, {"error": "not found"})
        with open(path, "rb") as f:
            data = f.read()
        self._send(200, data, MIME.get(os.path.splitext(path)[1].lower(), "application/octet-stream"))

    def _media(self, name):
        path = os.path.normpath(os.path.join(MEDIA_DIR, name))
        if not path.startswith(MEDIA_DIR) or not os.path.isfile(path):
            return self._send(404, {"error": "not found"})
        size = os.path.getsize(path)
        rng = self.headers.get("Range")
        try:
            if rng:
                m = re.match(r"bytes=(\d*)-(\d*)", rng)
                start = int(m.group(1)) if m.group(1) else 0
                end = int(m.group(2)) if m.group(2) else size - 1
                end = min(end, size - 1)
                length = max(0, end - start + 1)
                with open(path, "rb") as f:
                    f.seek(start)
                    data = f.read(length)
                self.send_response(206)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(length))
                self.end_headers()
                self.wfile.write(data)
                return
        except Exception:
            pass
        with open(path, "rb") as f:
            data = f.read()
        self._send(200, data, "video/mp4", {"Accept-Ranges": "bytes"})

    def _json_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b"{}"
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    # ---------- routes ----------
    def do_OPTIONS(self):
        self._send(204, b"", "text/plain")

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        u = urlparse(self.path)
        p = u.path
        if p in ("/favicon.ico", "/icon.png", "/favicon.png"):
            data = favicon_bytes(64)
            if not data:
                return self._send(404, {"error": "no icon"})
            return self._send(200, data, "image/png")
        if p == "/api/theme":
            return self._send(200, {"theme": THEME["value"]})
        if p == "/api/ping":
            return self._send(200, {"app": "glean", "version": VERSION, "db": DB_PATH,
                                     "frozen": bool(getattr(sys, "frozen", False))})
        if p in ("/", "/dashboard", "/dashboard.html"):
            return self._file(os.path.join(RES, "dashboard.html"))
        if p in ("/demo", "/demo.html"):
            return self._file(os.path.join(RES, "demo.html"))
        if p == "/probe.js":
            return self._file(os.path.join(RES, "probe.js"))
        if p.startswith("/media/"):
            return self._media(p[len("/media/"):])
        if p == "/api/record":
            qs = parse_qs(u.query)
            try:
                rid = int(qs.get("id", ["0"])[0])
            except Exception:
                rid = 0
            r = fetch_record(rid)
            if not r:
                return self._send(404, {"error": "no such record"})
            return self._send(200, r)
        if p == "/api/records":
            qs = parse_qs(u.query)
            return self._send(200, {
                "records": fetch_records(int(qs.get("limit", ["120"])[0]), qs.get("verdict", ["all"])[0]),
                "stats": stats(),
            })
        if p in ("/overlay", "/overlay.html"):
            return self._file(os.path.join(RES, "overlay.html"))
        if p == "/api/overlay/state":
            return self._send(200, _overlay_state())
        if p == "/api/report":
            qs = parse_qs(u.query)
            period = qs.get("period", ["day"])[0]
            if period not in ("day", "week", "month"):
                period = "day"
            anchor = qs.get("anchor", [None])[0]
            try:
                return self._send(200, build_report(period, anchor))
            except Exception as e:
                return self._send(500, {"error": repr(e)})
        if p == "/api/commits":
            qs = parse_qs(u.query)
            scope = (qs.get("scope", ["today"])[0] or "today").strip()
            try:
                limit = int(qs.get("limit", ["40"])[0])
            except Exception:
                limit = 40
            return self._send(200, {"scope": scope, "items": fetch_commits(scope, limit),
                                    "stats": redeem_stats()})
        if p == "/api/redeem_stats":
            return self._send(200, redeem_stats())
        if p == "/api/marks":
            qs = parse_qs(u.query)
            limit = max(1, min(500, int(qs.get("limit", ["50"])[0])))
            with db() as c:
                rows = [dict(r) for r in c.execute(
                    "SELECT * FROM marks ORDER BY id DESC LIMIT ?", (limit,))]
            return self._send(200, {"marks": rows})
        if p == "/api/diag":
            # 环境自检：朋友机器上采不到时，让他打开这个地址把 JSON 发回来就够了
            import platform
            out = {"ok": True, "python": platform.python_version(),
                   "frozen": getattr(sys, "frozen", False),
                   "os": platform.platform()}
            try:
                ctypes.windll.shcore.GetDpiForMonitor
                out["dpi"] = "ok"
            except Exception:
                pass
            try:
                import douyin_pc as D
                hwnd, rect = D.find_douyin_window()
                out["douyin_window"] = bool(hwnd)
                if hwnd:
                    out["douyin_size"] = [rect.right - rect.left, rect.bottom - rect.top]
                    bgra, w, h = D.grab(hwnd, rect)
                    # 全黑 = PrintWindow 拿不到画面（权限/独占全屏/渲染方式变了）
                    step = 4000
                    px = [bgra[i] for i in range(0, min(len(bgra), 400000), step)]
                    out["frame_bytes"] = len(bgra)
                    out["frame_brightness"] = round(sum(px) / max(1, len(px)), 1)
                    try:
                        ocr = D.Ocr()
                        out["ocr"] = "ok"
                        lines = ocr.recognize(bgra, w, h)
                        out["ocr_lines"] = len(lines)
                        x0, y0 = int(w * 0.004), int(hh := h * 0.70)
                        cap = D.crop_bgra(bgra, w, h, x0, int(y0), int(w * 0.66), int(h * 0.975))
                        cl = ocr.recognize(*cap)
                        out["caption_lines"] = len(cl)
                        out["caption_sample"] = [D.squeeze(t) for t, *_ in cl][:4]
                        pb = D.crop_bgra(bgra, w, h, int(w * 0.10), int(h * 0.93),
                                         int(w * 0.36), int(h * 0.975))
                        out["progress_text"] = [D.squeeze(t) for t, *_ in ocr.recognize(*pb)][:3]
                        out["progress_parsed"] = D.parse_progress(ocr.recognize(*pb))
                    except Exception as e:
                        out["ocr"] = "失败：%r" % (e,)
                try:
                    out["refs"] = len(D.recent_refs())
                except Exception as e:
                    out["refs"] = "失败：%r" % (e,)
            except Exception as e:
                out["douyin"] = "失败：%r" % (e,)
            try:
                import ai
                out["ai_configured"] = bool(ai.load_config().get("api_key"))
            except Exception:
                out["ai_configured"] = None
            return self._send(200, out)

        if p == "/api/topic/list":
            # 可选类型清单（看板的下拉用）
            return self._send(200, {"topics": ai.TOPICS + [ai.OTHER]})
        if p == "/api/ai/config":
            return self._send(200, ai.public_config())
        if p == "/api/ai/summaries":
            qs = parse_qs(u.query)
            limit = max(1, min(120, int(qs.get("limit", ["30"])[0])))
            return self._send(200, {"items": fetch_summaries(limit)})
        if p == "/api/ai/labels":
            qs = parse_qs(u.query)
            limit = max(1, min(500, int(qs.get("limit", ["50"])[0])))
            with db() as c:
                rows = [dict(r) for r in c.execute(
                    "SELECT id, title, ai_title, ai_topic, ai_conf, verdict "
                    "FROM sessions WHERE ai_topic IS NOT NULL "
                    "ORDER BY id DESC LIMIT ?", (limit,))]
            return self._send(200, {"labels": rows, "topics": ai.TOPICS})
        if p == "/api/export.csv":
            rows = fetch_records(10000)
            buf = io.StringIO()
            keys = ["ended_at", "title", "author", "duration", "media_played",
                    "visible_ratio", "completion", "loops", "rewinds", "attention", "verdict"]
            w = csv.DictWriter(buf, fieldnames=keys, extrasaction="ignore")
            w.writeheader()
            for r in rows:
                w.writerow(r)
            return self._send(200, "\ufeff" + buf.getvalue(), "text/csv; charset=utf-8")
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        p = urlparse(self.path).path
        if p == "/api/theme":
            b = self._json_body() or {}
            v = (b.get("theme") or "").strip()
            if v not in ("auto", "light", "dark"):
                return self._send(400, {"ok": False, "error": "未知主题"})
            THEME["value"] = v
            save_ui()
            return self._send(200, {"ok": True, "theme": v})
        if p == "/ingest":
            body = self._json_body()
            n = insert_records([body] if isinstance(body, dict) else body)
            return self._send(200, {"ok": True, "saved": n})
        if p == "/api/seed":
            return self._send(200, {"ok": True, "saved": seed()})
        if p in ("/overlay", "/overlay.html"):
            return self._file(os.path.join(RES, "overlay.html"))
        if p == "/api/overlay/state":
            return self._send(200, _overlay_state())
        if p == "/api/report":
            qs = parse_qs(u.query)
            period = qs.get("period", ["day"])[0]
            if period not in ("day", "week", "month"):
                period = "day"
            anchor = qs.get("anchor", [None])[0]
            try:
                return self._send(200, build_report(period, anchor))
            except Exception as e:
                return self._send(500, {"error": repr(e)})
        if p == "/api/marks":
            qs = parse_qs(u.query)
            limit = max(1, min(500, int(qs.get("limit", ["50"])[0])))
            with db() as c:
                rows = [dict(r) for r in c.execute(
                    "SELECT * FROM marks ORDER BY id DESC LIMIT ?", (limit,))]
            return self._send(200, {"marks": rows})
        if p == "/api/overlay/move":
            b = self._json_body() or {}
            ok = _overlay_move(b.get("dx") or 0, b.get("dy") or 0)
            return self._send(200, {"ok": ok})
        if p == "/api/overlay/hide":
            OVERLAY["hidden"] = True
            return self._send(200, {"ok": True})
        if p == "/api/commit":
            b = self._json_body() or {}
            if not (b.get("title") or "").strip():
                return self._send(400, {"ok": False, "error": "没有标题，存不下"})
            try:
                out = create_commit(b)
            except Exception as e:
                return self._send(200, {"ok": False, "error": repr(e)})
            return self._send(200, dict(out, ok=True))
        if p == "/api/redeem":
            b = self._json_body() or {}
            mid = b.get("id")
            if not mid:
                return self._send(400, {"ok": False, "error": "缺少 id"})
            note = (b.get("note") or "").strip() or None
            # 勾选不算做完（v1.1 §05「留下产出物」）：除了「只看过」，兑现都得留下一句证据
            with db() as c:
                row = c.execute("SELECT intent FROM marks WHERE id = ? AND kind = 'commit'",
                                (mid,)).fetchone()
            intent = (row["intent"] if row else "") or ""
            if intent not in ("", "只看过") and not note:
                return self._send(200, {"ok": False,
                                        "error": "先留下一句：这句话还成立吗 / 跑出来的结果 / 你抄的三行"})
            with lock, db() as c:
                c.execute("UPDATE marks SET redeemed_at = ?, redeem_note = COALESCE(?, redeem_note) "
                          "WHERE id = ? AND kind = 'commit'", (_hhmmss(), note, mid))
                ok = c.execute("SELECT redeemed_at FROM marks WHERE id = ?", (mid,)).fetchone()
            return self._send(200, {"ok": bool(ok and ok[0]), "redeemed_at": ok[0] if ok else None,
                                    "stats": redeem_stats()})
        if p == "/api/schedule":
            b = self._json_body() or {}
            mid, scope = b.get("id"), (b.get("scope") or "tonight").strip()
            if not mid:
                return self._send(400, {"ok": False, "error": "缺少 id"})
            due = b.get("due_at") or due_for(scope)
            with lock, db() as c:
                c.execute("UPDATE marks SET due_at = ?, dropped = 0 WHERE id = ? AND kind = 'commit'",
                          (due, mid))
            return self._send(200, {"ok": True, "due_at": due, "stats": redeem_stats()})
        if p == "/api/drop_commit":
            b = self._json_body() or {}
            mid = b.get("id")
            if not mid:
                return self._send(400, {"ok": False, "error": "缺少 id"})
            with lock, db() as c:
                c.execute("UPDATE marks SET dropped = 1 WHERE id = ? AND kind = 'commit'", (mid,))
            return self._send(200, {"ok": True, "stats": redeem_stats()})
        if p == "/api/mark":
            b = self._json_body() or {}
            kind = (b.get("kind") or "").strip()
            if kind not in MARK_KINDS:
                return self._send(400, {"ok": False, "error": "未知标记类型"})
            now = time.strftime("%Y-%m-%dT%H:%M:%S")
            with lock, db() as c:
                rid = _match_session(c, b.get("item_id"), b.get("title"))
                c.execute(
                    "INSERT INTO marks (kind, title, author, item_id, duration, position, "
                    "media, gist, record_id, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (kind, b.get("title"), b.get("author"), b.get("item_id"),
                     b.get("duration"), b.get("position"), b.get("media"),
                     (b.get("gist") or "").strip() or None, rid, now))
                mid = c.execute("SELECT last_insert_rowid()").fetchone()[0]
            return self._send(200, {"ok": True, "id": mid, "kind": kind})
        if p == "/api/mark/update":
            b = self._json_body() or {}
            mid = b.get("id")
            if not mid:
                return self._send(400, {"ok": False, "error": "缺少 id"})
            fields, args = [], []
            if "kind" in b:
                k = (b.get("kind") or "").strip()
                if k not in MARK_KINDS:
                    return self._send(400, {"ok": False, "error": "未知标记类型"})
                fields.append("kind = ?"); args.append(k)
            for key in ("title", "gist", "author"):
                if key in b:
                    v = b.get(key)
                    v = v.strip() if isinstance(v, str) else v
                    fields.append("%s = ?" % key); args.append(v or None)
            if not fields:
                return self._send(400, {"ok": False, "error": "没有要改的字段"})
            with lock, db() as c:
                if "title" in b:
                    # 改标题后重新对一次记录，别让关联挂在旧标题上
                    fields.append("record_id = ?")
                    args.append(_match_session(c, None, (b.get("title") or "").strip()))
                args.append(mid)
                c.execute("UPDATE marks SET " + ", ".join(fields) + " WHERE id = ?", args)
                row = c.execute("SELECT * FROM marks WHERE id = ?", (mid,)).fetchone()
            if not row:
                return self._send(404, {"ok": False, "error": "没有这条标记"})
            return self._send(200, {"ok": True, "mark": dict(row)})
        if p == "/api/mark/delete":
            b = self._json_body() or {}
            mid = b.get("id")
            if not mid:
                return self._send(400, {"ok": False, "error": "缺少 id"})
            with lock, db() as c:
                n = c.execute("DELETE FROM marks WHERE id = ?", (mid,)).rowcount
            return self._send(200, {"ok": bool(n), "deleted": n})
        if p == "/api/ai/config":
            b = self._json_body() or {}
            try:
                ai.save_config(
                    base_url=b.get("base_url"),
                    model=b.get("model"),
                    api_key=b.get("api_key"),
                    enabled=b.get("enabled"))
            except Exception as e:
                return self._send(400, {"ok": False, "error": "保存失败：%r" % (e,)})
            return self._send(200, {"ok": True, "config": ai.public_config()})
        if p == "/api/ai/test":
            try:
                return self._send(200, dict(ai.test_connection(), ok=True))
            except ai.AiError as e:
                return self._send(200, {"ok": False, "error": str(e), "raw": e.raw})
            except Exception as e:
                return self._send(200, {"ok": False, "error": repr(e)})
        if p == "/api/ai/chat":
            b = self._json_body() or {}
            q = (b.get("q") or "").strip()
            if not q:
                return self._send(400, {"ok": False, "error": "问题是空的"})
            if not ai.load_config().get("api_key"):
                return self._send(200, {"ok": False, "error": "还没配置模型，去设置里填 key"})
            items = fetch_summaries(max(6, min(40, int(b.get("limit") or 24))))
            if not items:
                return self._send(200, {"ok": False, "error": "还没有归纳成果，去浮窗或标记页点几次「AI 归纳」"})
            ctx = []
            for it in items:
                s = it.get("summary") or {}
                bits = ["《%s》" % (it.get("title") or "无标题")]
                if it.get("author"):
                    bits.append("作者" + str(it["author"]))
                if s.get("summary"):
                    bits.append("摘要：" + str(s["summary"]))
                if s.get("points"):
                    bits.append("要点：" + "；".join(str(x) for x in s["points"][:3]))
                if s.get("use"):
                    bits.append("可用：" + str(s["use"]))
                if s.get("genre"):
                    bits.append("体裁：" + str(s["genre"]))
                if it.get("url"):
                    bits.append("链接：" + str(it["url"]))
                ctx.append("- " + " | ".join(bits))
            try:
                ans = ai.chat_about(q, "\n".join(ctx), history=b.get("history"))
            except ai.AiError as e:
                return self._send(200, {"ok": False, "error": str(e)})
            except Exception as e:
                return self._send(200, {"ok": False, "error": repr(e)})
            return self._send(200, {"ok": True, "answer": ans, "used": len(items)})
        if p == "/api/link/claim":
            # 抖音是「切走那一刻」才把这条的 id 写进 leveldb，经常比我们入库晚几秒。
            # 采集器入库后会在后台反复来这里「补链接」：按时长认出是哪条，再回填 url。
            b = self._json_body() or {}
            title = (b.get("title") or "").strip()
            dur = float(b.get("duration") or 0)
            if not title or dur <= 0:
                return self._send(200, {"ok": False, "url": ""})
            url = ""
            try:
                import douyin_pc
                links = douyin_pc.known_links()          # 时长(ms) → 链接，含历史
                for d_ms, u in links.items():
                    if abs(d_ms / 1000.0 - dur) <= 2:
                        url = u
                        break
            except Exception as e:
                return self._send(200, {"ok": False, "url": "", "error": repr(e)})
            if not url:
                return self._send(200, {"ok": False, "url": ""})
            with lock, db() as c:
                row = c.execute("SELECT id FROM sessions WHERE title = ? AND (url IS NULL OR url = '') "
                                "ORDER BY id DESC LIMIT 1", (title,)).fetchone()
                if row:
                    c.execute("UPDATE sessions SET url = ? WHERE id = ?", (url, row["id"]))
            return self._send(200, {"ok": True, "url": url})

        if p == "/api/link/paste":
            # 用户在分享面板点了「复制链接」，采集器监听到剪贴板变化后打这里
            b = self._json_body() or {}
            link = (b.get("url") or "").strip()
            if not link:
                return self._send(200, {"ok": False})
            title = LINK_WAIT.get("title") or ""
            with lock, db() as c:
                if title:
                    c.execute("UPDATE sessions SET url = ? WHERE id = ("
                              "SELECT id FROM sessions WHERE title = ? ORDER BY id DESC LIMIT 1)",
                              (link, title))
                else:
                    c.execute("UPDATE sessions SET url = ? WHERE id = ("
                              "SELECT id FROM sessions ORDER BY id DESC LIMIT 1)", (link,))
            LINK_WAIT["title"] = ""
            return self._send(200, {"ok": True, "url": link})

        if p == "/api/link/grab":
            # 用户点「取链接」：真的点开抖音的分享面板复制一次，拿到确切短链
            b = self._json_body() or {}
            title = (b.get("title") or "").strip()
            try:
                import douyin_pc
                link, err = douyin_pc.grab_share_link()
            except Exception as e:
                return self._send(200, {"ok": False, "error": "取链接失败：%r" % (e,)})
            if not link:
                # err 是 (mode, 说明) 时表示「面板已打开，等用户点复制」
                if isinstance(err, tuple):
                    LINK_WAIT["title"] = title
                    return self._send(200, {"ok": False, "panel": True, "error": err[1]})
                return self._send(200, {"ok": False, "error": err or "没拿到链接"})
            with lock, db() as c:
                if title:
                    c.execute("UPDATE sessions SET url = ? WHERE id = ("
                              "SELECT id FROM sessions WHERE title = ? ORDER BY id DESC LIMIT 1)",
                              (link, title))
                else:
                    c.execute("UPDATE sessions SET url = ? WHERE id = ("
                              "SELECT id FROM sessions ORDER BY id DESC LIMIT 1)", (link,))
            return self._send(200, {"ok": True, "url": link})

        if p == "/api/topic/set":
            b = self._json_body() or {}
            rid, topic = b.get("id"), (b.get("topic") or "").strip()
            if topic not in ai.TOPIC_SET and topic != ai.OTHER:
                return self._send(400, {"ok": False, "error": "类型不在清单里"})
            if not rid:
                return self._send(400, {"ok": False, "error": "缺少记录 id"})
            with db() as c:
                row = c.execute("SELECT title FROM sessions WHERE id = ?", (int(rid),)).fetchone()
            if not row:
                return self._send(404, {"ok": False, "error": "没有这条记录"})
            title = row["title"] or ""
            with lock, db() as c:
                c.execute("UPDATE sessions SET ai_topic=?, ai_conf=?, ai_topic_ver=? WHERE id=?",
                          (topic, 1.0, ai.TOPIC_VER, int(rid)))
                # 人工纠正进 ai_labels（source='human'）：同一个标题以后永远按这个类型走，
                # 而且会被当作 few-shot 例子喂给模型
                try:
                    c.execute("INSERT OR REPLACE INTO ai_labels "
                              "(title_hash, model, topic, conf, fixed_title, gist, created_at, source, title) "
                              "VALUES (?,?,?,?,?,?,?,?,?)",
                              (ai.title_key(title), "human", topic, 1.0, None, None,
                               time.strftime("%Y-%m-%dT%H:%M:%S"), "human", title))
                except Exception as e:
                    sys.stderr.write("人工纠正写缓存失败：%r\n" % (e,))
            return self._send(200, {"ok": True, "id": int(rid), "topic": topic})

        if p == "/api/ai/summarize":
            b = self._json_body() or {}
            rid = b.get("id")
            url = (b.get("url") or "").strip()
            title, author, ocr, tags = (b.get("title") or "").strip(), b.get("author") or "", "", []
            if rid:
                with db() as c:
                    row = c.execute("SELECT title, author, caption, url FROM sessions WHERE id = ?",
                                    (int(rid),)).fetchone()
                if not row:
                    return self._send(404, {"ok": False, "error": "没有这条记录"})
                title = title or (row["title"] or "")
                author = author or (row["author"] or "")
                url = url or (row["url"] or "")
                try:
                    cap = json.loads(row["caption"] or "null") or {}
                    ocr = "\n".join(cap.get("lines") or [])
                    tags = cap.get("tags") or []
                except Exception:
                    pass
            if not rid and (url or title):
                # 浮窗只带了链接/标题：先按链接对，再按标题对 —— 对上就能带上 OCR 原文，
                # 结果也能存回那条记录
                hit = None
                with db() as c:
                    if url:
                        hit = c.execute("SELECT id FROM sessions WHERE url = ? ORDER BY id DESC LIMIT 1",
                                        (url,)).fetchone()
                    if not hit and title:
                        hit = c.execute("SELECT id FROM sessions WHERE title = ? ORDER BY id DESC LIMIT 1",
                                        (title,)).fetchone()
                if hit:
                    rid = hit[0]
                    with db() as c:
                        row = c.execute("SELECT title, author, caption, url FROM sessions WHERE id = ?",
                                        (rid,)).fetchone()
                    title = title or (row["title"] or "")
                    author = author or (row["author"] or "")
                    url = url or (row["url"] or "")
                    try:
                        cap = json.loads(row["caption"] or "null") or {}
                        ocr = "\n".join(cap.get("lines") or [])
                        tags = cap.get("tags") or []
                    except Exception:
                        pass
            if not title and not url:
                return self._send(400, {"ok": False, "error": "没有标题也没有链接，没法归纳"})
            if not ai.load_config().get("api_key"):
                return self._send(200, {"ok": False, "error": "还没配置模型，去设置里填 key"})
            try:
                out = ai.summarize(title, author, ocr, tags, url=url)
            except ai.AiError as e:
                return self._send(200, {"ok": False, "error": str(e), "raw": e.raw})
            except Exception as e:
                return self._send(200, {"ok": False, "error": repr(e)})
            if rid:
                with lock, db() as c:
                    # 归纳时顺手把链接补上：采集器没读到的时候，浮窗这条就是唯一来源
                    c.execute("UPDATE sessions SET ai_summary = ?, url = CASE WHEN COALESCE(url,'') = '' "
                              "THEN ? ELSE url END WHERE id = ?",
                              (json.dumps(out, ensure_ascii=False), url, int(rid)))
            elif url:
                # 这条还没入库：先挂在链接上，等 ingest 落库时回填（见 insert_records）
                if len(PENDING_AI) > 60:
                    PENDING_AI.clear()
                PENDING_AI[url] = dict(out, at_record=0)
            return self._send(200, {"ok": True, "summary": out, "pending": bool(url and not rid)})
        if p == "/api/ai/analyze":
            b = self._json_body() or {}
            # limit<=0 = 全量（把还没归类的都跑掉）；看板「分析所有」和每小时自动分析都走这里
            raw = int(b.get("limit") or 0)
            limit = 1000 if raw <= 0 else max(1, min(1000, raw))
            try:
                out = ai.analyze_db(limit, bool(b.get("force")),
                                    logger=lambda m: sys.stderr.write(m + "\n"))
                return self._send(200, dict(out, ok=True))
            except ai.AiError as e:
                return self._send(200, {"ok": False, "error": str(e), "raw": e.raw})
            except Exception as e:
                return self._send(200, {"ok": False, "error": repr(e)})
        if p == "/api/clear":
            with lock, db() as c:
                c.execute("DELETE FROM sessions")
            return self._send(200, {"ok": True})
        return self._send(404, {"error": "not found"})


def main():
    global PORT
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=PORT)
    args = ap.parse_args()
    PORT = args.port
    load_ui()
    init_db()
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print("拾穗采集服务已启动   http://127.0.0.1:%d/" % PORT)
    print("  看板：/        演示视频页：/demo")
    print("  数据库：%s" % DB_PATH)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")


if __name__ == "__main__":
    main()
