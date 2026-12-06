"""SQLite store for the audit log and restore jobs (steps + log lines)."""
import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone

_lock = threading.Lock()
_path = None

PG_REQUEST_SCHEMA = """
-- PostgreSQL changes filed by a requester; run when someone else approves
CREATE TABLE IF NOT EXISTS pg_request (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  cluster TEXT NOT NULL,
  created_at TEXT NOT NULL,
  user TEXT NOT NULL,
  operation TEXT NOT NULL,           -- pg_admin.OPERATIONS
  params TEXT NOT NULL DEFAULT '{}', -- the form (never a password), as {key: [values]}
  secret TEXT NOT NULL DEFAULT '',   -- SCRAM verifier for password operations; cleared once decided
  sql TEXT NOT NULL DEFAULT '',      -- what the approver sees (passwords masked); re-planned SQL must match
  summary TEXT NOT NULL DEFAULT '{}',-- audit-style detail
  reason TEXT NOT NULL DEFAULT '',
  ticket TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL,              -- pending | running | succeeded | failed | rejected | cancelled | expired
  expires_at TEXT NOT NULL,
  decided_by TEXT NOT NULL DEFAULT '',
  decided_at TEXT,
  decided_note TEXT NOT NULL DEFAULT '',
  finished_at TEXT,
  message TEXT NOT NULL DEFAULT ''   -- i18n key of the failure
);
"""

SCHEMA = PG_REQUEST_SCHEMA + """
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
  status TEXT NOT NULL,            -- pending | running | succeeded | warning | failed | rolled_back
                                   -- | interrupted | rejected | cancelled | expired
  target_type TEXT NOT NULL,       -- time | immediate | latest
  target TEXT NOT NULL DEFAULT '', -- timestamp with zone (time)
  backup_set TEXT NOT NULL DEFAULT '',
  node TEXT NOT NULL,
  keep_old INTEGER NOT NULL DEFAULT 1,
  message TEXT NOT NULL DEFAULT ''
);
-- approval columns are added by _migrate() so that 1.0 / 1.1 databases get them too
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


# columns added after 1.0 (approval workflow and multi-cluster)
JOB_COLUMNS = [
    ("cluster", "TEXT NOT NULL DEFAULT ''"),
    ("reason", "TEXT NOT NULL DEFAULT ''"),        # why (required on request)
    ("ticket", "TEXT NOT NULL DEFAULT ''"),        # change / incident number
    ("emergency", "INTEGER NOT NULL DEFAULT 0"),   # break-glass: ran without approval
    ("expires_at", "TEXT"),                         # a pending request lapses after this
    ("decided_by", "TEXT NOT NULL DEFAULT ''"),    # approver, or who rejected / cancelled
    ("decided_at", "TEXT"),
    ("decided_note", "TEXT NOT NULL DEFAULT ''"),
    ("review_by", "TEXT NOT NULL DEFAULT ''"),     # after-the-fact review of an emergency restore
    ("review_at", "TEXT"),
    ("review_note", "TEXT NOT NULL DEFAULT ''"),
]
ACTIVE = ("pending", "running")
FINAL = ("succeeded", "warning", "failed", "rolled_back", "interrupted")


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def lock():
    return _lock


def conn():
    return _conn()


@contextmanager
def _conn():
    c = sqlite3.connect(_path, timeout=30)
    c.row_factory = sqlite3.Row
    c.create_function("casefold", 1, lambda v: str(v).casefold() if v is not None else None, deterministic=True)
    try:
        with c:
            yield c
    finally:
        c.close()


def init(data_dir):
    global _path
    os.makedirs(data_dir, exist_ok=True)
    _path = os.path.join(data_dir, "pitr-console.db")
    with _lock, _conn() as c:
        c.executescript(SCHEMA)
        have = [r[1] for r in c.execute("PRAGMA table_info(job)")]
        for col, ddl in JOB_COLUMNS:
            if col not in have:
                c.execute(f"ALTER TABLE job ADD COLUMN {col} {ddl}")
        # 1.0 jobs had no cluster: fill it in from the audit log, which always recorded the cluster of a restore request
        c.execute("UPDATE job SET cluster = coalesce((SELECT a.target FROM audit_log a "
                  "WHERE a.action = 'restore_request' AND json_extract(a.detail, '$.job') = job.id), '') "
                  "WHERE cluster = ''")
        # a restart kills the worker thread: mark unfinished jobs
        c.execute("UPDATE job SET status='interrupted', finished_at=?, message='console restarted during the job' "
                  "WHERE status='running'", (now(),))
        c.execute("UPDATE job_step SET status='failed', note='interrupted' WHERE status='running'")
        c.execute("UPDATE pg_request SET status='failed', message='pg_failed', secret='', finished_at=? "
                  "WHERE status='running'", (now(),))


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

def create_job(cluster, user, target_type, target, backup_set, node, keep_old, step_keys,
               reason="", ticket="", emergency=False, ttl_seconds=4 * 3600):
    """A pending request (or, for an emergency, a running job). None when the cluster already has
    a pending or running one: one at a time per cluster, so an approval can never collide."""
    with _lock, _conn() as c:
        if c.execute(f"SELECT 1 FROM job WHERE status IN {ACTIVE} AND cluster=?", (cluster,)).fetchone():
            return None
        expires = datetime.fromtimestamp(datetime.now(timezone.utc).timestamp() + ttl_seconds,
                                         timezone.utc).isoformat(timespec="seconds")
        cur = c.execute("INSERT INTO job(cluster, created_at, user, status, target_type, target, backup_set, node, "
                        "keep_old, reason, ticket, emergency, expires_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (cluster, now(), user, "running" if emergency else "pending", target_type, target,
                         backup_set, node, int(keep_old), reason, ticket, int(bool(emergency)),
                         None if emergency else expires))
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


def approve(job_id, approver):
    """pending -> running, unless it expired or the approver is the requester. True when it moved."""
    with _lock, _conn() as c:
        cur = c.execute("UPDATE job SET status='running', decided_by=?, decided_at=? "
                        "WHERE id=? AND status='pending' AND user<>? AND expires_at>?",
                        (approver, now(), job_id, approver, now()))
        return cur.rowcount == 1


def decide(job_id, user, status, note="", only_requester=False):
    """pending -> rejected | cancelled. True when it moved."""
    assert status in ("rejected", "cancelled")
    sql = "UPDATE job SET status=?, decided_by=?, decided_at=?, decided_note=?, finished_at=? WHERE id=? AND status='pending'"
    args = [status, user, now(), note, now(), job_id]
    if only_requester:
        sql += " AND user=?"
        args.append(user)
    with _lock, _conn() as c:
        if c.execute(sql, args).rowcount != 1:
            return False
        c.execute("UPDATE job_step SET status='skipped' WHERE job_id=? AND status='pending'", (job_id,))
        return True


def expire_stale():
    """pending requests past expires_at -> expired; returns them (for the audit log)."""
    with _lock, _conn() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM job WHERE status='pending' AND expires_at<=?", (now(),))]
        for r in rows:
            c.execute("UPDATE job SET status='expired', finished_at=? WHERE id=? AND status='pending'", (now(), r["id"]))
            c.execute("UPDATE job_step SET status='skipped' WHERE job_id=? AND status='pending'", (r["id"],))
    return rows


def review(job_id, reviewer, note):
    """After-the-fact review of a finished emergency restore, by someone other than who ran it."""
    with _lock, _conn() as c:
        cur = c.execute(f"UPDATE job SET review_by=?, review_at=?, review_note=? WHERE id=? AND emergency=1 "
                        f"AND review_by='' AND status IN {FINAL} AND user<>?",
                        (reviewer, now(), note, job_id, reviewer))
        return cur.rowcount == 1


def active_job(cluster):
    with _conn() as c:
        r = c.execute(f"SELECT * FROM job WHERE status IN {ACTIVE} AND cluster=? ORDER BY id DESC LIMIT 1",
                      (cluster,)).fetchone()
    return dict(r) if r else None


def pending_jobs():
    with _conn() as c:
        return [dict(r) for r in c.execute("SELECT * FROM job WHERE status='pending' ORDER BY id")]


def unreviewed_jobs():
    with _conn() as c:
        return [dict(r) for r in c.execute(
            f"SELECT * FROM job WHERE emergency=1 AND review_by='' AND status IN {FINAL} ORDER BY id")]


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


def list_jobs(cluster="", view="", limit=200):
    conds, args = [], []
    if cluster:
        conds.append("cluster=?"); args.append(cluster)
    if view == "pending":
        conds.append("status='pending'")
    elif view == "review":
        conds.append(f"emergency=1 AND review_by='' AND status IN {FINAL}")
    where = ("WHERE " + " AND ".join(conds)) if conds else ""
    with _conn() as c:
        rows = c.execute(f"SELECT * FROM job {where} ORDER BY id DESC LIMIT ?", args + [limit]).fetchall()
    return [dict(r) for r in rows]


# ── PostgreSQL change requests ─────────────────────────────────────────

PG_OPEN = ("pending", "running")


def create_pg_request(cluster, user, operation, params, secret, sql, summary, reason, ticket, ttl_seconds):
    expires = datetime.fromtimestamp(datetime.now(timezone.utc).timestamp() + ttl_seconds,
                                     timezone.utc).isoformat(timespec="seconds")
    with _lock, _conn() as c:
        return c.execute("INSERT INTO pg_request(cluster, created_at, user, operation, params, secret, sql, summary, "
                         "reason, ticket, status, expires_at) VALUES (?,?,?,?,?,?,?,?,?,?, 'pending', ?)",
                         (cluster, now(), user, operation, json.dumps(params, ensure_ascii=False), secret or "", sql,
                          json.dumps(summary, ensure_ascii=False), reason, ticket, expires)).lastrowid


def get_pg_request(req_id):
    with _conn() as c:
        r = c.execute("SELECT * FROM pg_request WHERE id=?", (req_id,)).fetchone()
    return dict(r) if r else None


def claim_pg_request(req_id, approver):
    """pending -> running for someone other than the requester, before it expires. The caller holds
    lock() (it also checks for restore jobs under it), so this does not take it."""
    with _conn() as c:
        return c.execute("UPDATE pg_request SET status='running', decided_by=?, decided_at=? "
                         "WHERE id=? AND status='pending' AND user<>? AND expires_at>?",
                         (approver, now(), req_id, approver, now())).rowcount == 1


def finish_pg_request(req_id, status, message="", note=None):
    with _lock, _conn() as c:
        c.execute("UPDATE pg_request SET status=?, message=?, secret='', finished_at=?"
                  + (", decided_note=?" if note is not None else "") + " WHERE id=?",
                  [status, message, now()] + ([note] if note is not None else []) + [req_id])


def decide_pg_request(req_id, user, status, note="", only_requester=False):
    """pending -> rejected | cancelled. True when it moved."""
    assert status in ("rejected", "cancelled")
    sql = ("UPDATE pg_request SET status=?, decided_by=?, decided_at=?, decided_note=?, finished_at=?, secret='' "
           "WHERE id=? AND status='pending'")
    args = [status, user, now(), note, now(), req_id]
    if only_requester:
        sql += " AND user=?"
        args.append(user)
    else:
        sql += " AND user<>?"
        args.append(user)
    with _lock, _conn() as c:
        return c.execute(sql, args).rowcount == 1


def expire_pg_requests():
    with _lock, _conn() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM pg_request WHERE status='pending' AND expires_at<=?", (now(),))]
        c.execute("UPDATE pg_request SET status='expired', secret='', finished_at=? WHERE status='pending' AND expires_at<=?",
                  (now(), now()))
    return rows


def pending_pg_requests():
    with _conn() as c:
        return [dict(r) for r in c.execute("SELECT * FROM pg_request WHERE status='pending' ORDER BY id")]


def list_pg_requests(cluster, limit=200):
    with _conn() as c:
        return [dict(r) for r in c.execute("SELECT * FROM pg_request WHERE cluster=? ORDER BY id DESC LIMIT ?",
                                           (cluster, limit))]


def table_page(table, source, page, size, view="", functions=()):
    """Filter the complete dataset before counting, sorting and pagination."""
    if source not in ("audit_log", "job"):
        raise ValueError("unknown table")
    conditions, args, order = table.sql()
    if source == "job" and view == "pending":
        conditions.append("status='pending'")
    elif source == "job" and view == "review":
        conditions.append(f"emergency=1 AND review_by='' AND status IN {FINAL}")
    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    with _conn() as c:
        for name, arity, fn in functions:
            c.create_function(name, arity, fn, deterministic=True)
        table.total = c.execute(f"SELECT count(*) FROM {source}{where}", args).fetchone()[0]
        table.size = size
        table.pages = max(1, (table.total + size - 1) // size)
        table.page = min(max(1, page), table.pages)
        rows = c.execute(f"SELECT * FROM {source}{where} ORDER BY {order} LIMIT ? OFFSET ?",
                         args + [size, (table.page - 1) * size]).fetchall()
    return [dict(r) for r in rows]


def audit_actions():
    with _conn() as c:
        return [r[0] for r in c.execute("SELECT DISTINCT action FROM audit_log ORDER BY action")]
