"""把历史记录按新模型重算 attention / verdict。
   只改这两列，不动原始测量数据，可反复执行。"""
import os, sqlite3, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import scoring

DB = os.path.join(os.environ["APPDATA"], "Glean", "glean.db")
conn = sqlite3.connect(DB)
conn.row_factory = sqlite3.Row
rows = conn.execute("SELECT id, media_played, duration, completion, loops, rewinds, visible_ratio, verdict FROM sessions").fetchall()
conn.close()

upd, before = [], {}
for r in rows:
    a, v = scoring.score(r["media_played"] or 0, r["duration"] or 0, r["completion"] or 0,
                         r["loops"] or 0, r["rewinds"] or 0, r["visible_ratio"] if r["visible_ratio"] is not None else 1)
    before[r["verdict"]] = before.get(r["verdict"], 0) + 1
    if abs((r["duration"] or 0)) and True:
        upd.append((a, v, r["id"]))

conn = sqlite3.connect(DB)
with conn:
    conn.executemany("UPDATE sessions SET attention=?, verdict=? WHERE id=?", upd)
conn.close()

conn = sqlite3.connect(DB); conn.row_factory = sqlite3.Row
after = {}
for r in conn.execute("SELECT verdict FROM sessions"):
    after[r["verdict"]] = after.get(r["verdict"], 0) + 1
conn.close()
print("重算 %d 条" % len(upd))
for k in ("high", "mid", "weak", "skipped"):
    print("  %-8s %3d → %3d" % (k, before.get(k, 0), after.get(k, 0)))
