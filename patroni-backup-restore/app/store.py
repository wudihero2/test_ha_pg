"""SQLite store for the audit log and restore jobs (steps + log lines)."""
import json
import os
import sqlite3
import threading
from datetime import datetime, timezone

_lock = threading.Lock()
_path = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  at TEXT NOT NULL,
  user TEXT NOT NULL,
  ip TEXT NOT NULL DEFAULT '',
  action TEXT NOT NULL,
  target TEXT NOT NULL DEFAULT '',
  detail TEXT NOT NULL DEFAULT '{}'
);
-- the audit log is append only
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit_log is append only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit_log is append only'); END;

CREATE TABLE IF NOT EXISTS job (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  cluster TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  finished_at TEXT,
  user TEXT NOT NULL,
  status TEXT NOT NULL,            -- running | succeeded | warning | failed | rolled_back | interrupted
  target_type TEXT NOT NULL,       -- time | immediate | latest
  target TEXT NOT NULL DEFAULT '', -- timestamp with zone (time)
  backup_set TEXT NOT NULL DEFAULT '',
  node TEXT NOT NULL,
  keep_old INTEGER NOT NULL DEFAULT 1,
  message TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS job_step (
  job_id INTEGER NOT NULL,
  idx INTEGER NOT NULL,
  key TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending',  -- pending | running | done | warning | failed | skipped
  started_at TEXT,
  finished_at TEXT,
  note TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (job_id, idx)
);
CREATE TABLE IF NOT EXISTS job_log (
  job_id INTEGER NOT NULL,
  seq INTEGER NOT NULL,
  at TEXT NOT NULL,
  line TEXT NOT NULL,
  PRIMARY KEY (job_id, seq)
);
"""


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _conn():
    c = sqlite3.connect(_path, timeout=30)
    c.row_factory = sqlite3.Row
    return c


def init(data_dir):
    global _path
    os.makedirs(data_dir, exist_ok=True)
    _path = os.path.join(data_dir, "pitr-console.db")
    with _lock, _conn() as c:
        c.executescript(SCHEMA)
        # 1.0 databases: jobs had no cluster column (one cluster per console)
        if "cluster" not in [r[1] for r in c.execute("PRAGMA table_info(job)")]:
            c.execute("ALTER TABLE job ADD COLUMN cluster TEXT NOT NULL DEFAULT ''")
        # fill it in from the audit log, which always recorded the cluster of a restore request
        c.execute("UPDATE job SET cluster = coalesce((SELECT a.target FROM audit_log a "
                  "WHERE a.action = 'restore_request' AND json_extract(a.detail, '$.job') = job.id), '') "
                  "WHERE cluster = ''")
        # a restart kills the worker thread: mark unfinished jobs
        c.execute("UPDATE job SET status='interrupted', finished_at=?, message='console restarted during the job' "
                  "WHERE status='running'", (now(),))
        c.execute("UPDATE job_step SET status='failed', note='interrupted' WHERE status='running'")


# ── audit ──────────────────────────────────────────────────────────────

def audit(user, ip, action, target="", detail=None):
    with _lock, _conn() as c:
        c.execute("INSERT INTO audit_log(at, user, ip, action, target, detail) VALUES (?,?,?,?,?,?)",
                  (now(), user, ip or "", action, target or "", json.dumps(detail or {}, ensure_ascii=False)))


def audit_page(page, size, action=""):
    where, args = "", []
    if action:
        where, args = "WHERE action = ?", [action]
    with _conn() as c:
        total = c.execute(f"SELECT count(*) FROM audit_log {where}", args).fetchone()[0]
        rows = c.execute(f"SELECT * FROM audit_log {where} ORDER BY id DESC LIMIT ? OFFSET ?",
                         args + [size, (page - 1) * size]).fetchall()
    return total, [dict(r) for r in rows]


# ── jobs ───────────────────────────────────────────────────────────────

def create_job(cluster, user, target_type, target, backup_set, node, keep_old, step_keys):
    """None when the cluster already has a running job (one job per cluster at a time)."""
    with _lock, _conn() as c:
        if c.execute("SELECT 1 FROM job WHERE status='running' AND cluster=?", (cluster,)).fetchone():
            return None
        cur = c.execute("INSERT INTO job(cluster, created_at, user, status, target_type, target, backup_set, node, "
                        "keep_old) VALUES (?,?,?,?,?,?,?,?,?)",
                        (cluster, now(), user, "running", target_type, target, backup_set, node, int(keep_old)))
        jid = cur.lastrowid
        c.executemany("INSERT INTO job_step(job_id, idx, key) VALUES (?,?,?)",
                      [(jid, i, k) for i, k in enumerate(step_keys)])
        return jid


def add_step(job_id, key):
    with _lock, _conn() as c:
        idx = c.execute("SELECT coalesce(max(idx), -1) + 1 FROM job_step WHERE job_id=?", (job_id,)).fetchone()[0]
        c.execute("INSERT INTO job_step(job_id, idx, key) VALUES (?,?,?)", (job_id, idx, key))


def set_step(job_id, key, status, note=None):
    with _lock, _conn() as c:
        sets, args = ["status=?"], [status]
        if status == "running":
            sets.append("started_at=?"); args.append(now())
        elif status in ("done", "warning", "failed", "skipped"):
            sets.append("finished_at=?"); args.append(now())
        if note is not None:
            sets.append("note=?"); args.append(note)
        c.execute(f"UPDATE job_step SET {', '.join(sets)} WHERE job_id=? AND key=?", args + [job_id, key])


def skip_pending(job_id):
    with _lock, _conn() as c:
        c.execute("UPDATE job_step SET status='skipped' WHERE job_id=? AND status='pending'", (job_id,))


def finish_job(job_id, status, message=""):
    with _lock, _conn() as c:
        c.execute("UPDATE job SET status=?, message=?, finished_at=? WHERE id=?", (status, message, now(), job_id))


def log(job_id, line):
    with _lock, _conn() as c:
        seq = c.execute("SELECT coalesce(max(seq), 0) + 1 FROM job_log WHERE job_id=?", (job_id,)).fetchone()[0]
        c.execute("INSERT INTO job_log(job_id, seq, at, line) VALUES (?,?,?,?)", (job_id, seq, now(), line))


def running_jobs():
    with _conn() as c:
        rows = c.execute("SELECT * FROM job WHERE status='running' ORDER BY id").fetchall()
    return [dict(r) for r in rows]


def running_job(cluster):
    with _conn() as c:
        r = c.execute("SELECT * FROM job WHERE status='running' AND cluster=? ORDER BY id DESC LIMIT 1",
                      (cluster,)).fetchone()
    return dict(r) if r else None


def get_job(job_id):
    with _conn() as c:
        j = c.execute("SELECT * FROM job WHERE id=?", (job_id,)).fetchone()
        if not j:
            return None
        steps = c.execute("SELECT * FROM job_step WHERE job_id=? ORDER BY idx", (job_id,)).fetchall()
    return dict(j), [dict(s) for s in steps]


def job_log(job_id, after=0, limit=2000):
    with _conn() as c:
        rows = c.execute("SELECT seq, at, line FROM job_log WHERE job_id=? AND seq>? ORDER BY seq LIMIT ?",
                         (job_id, after, limit)).fetchall()
    return [dict(r) for r in rows]


def list_jobs(cluster="", limit=200):
    where, args = ("WHERE cluster=?", [cluster]) if cluster else ("", [])
    with _conn() as c:
        rows = c.execute(f"SELECT * FROM job {where} ORDER BY id DESC LIMIT ?", args + [limit]).fetchall()
    return [dict(r) for r in rows]
