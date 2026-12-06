"""Portable SQLite snapshots and exclusive, in-process console database restore."""
import hashlib
import json
import os
import secrets
import sqlite3
import tempfile
import threading
import time
from contextlib import closing, contextmanager
from pathlib import Path

from . import store

MAX_UPLOAD = 64 * 1024 * 1024
BEFORE_RESTORE = "pitr-console.before-restore.db"


class DatabaseError(Exception):
    """The message is an i18n key suitable for the management page."""


class ActivityGate:
    """Normal requests/workers run concurrently; maintenance needs one sole request."""

    def __init__(self):
        self._lock = threading.Lock()
        self._active = 0
        self._exclusive = False

    def enter(self):
        with self._lock:
            if self._exclusive:
                return False
            self._active += 1
            return True

    def leave(self):
        with self._lock:
            self._active -= 1

    @contextmanager
    def exclusive(self):
        with self._lock:
            if self._exclusive or self._active != 1:
                raise DatabaseError("db_busy")
            self._exclusive = True
        try:
            yield
        finally:
            with self._lock:
                self._exclusive = False


gate = ActivityGate()


def _copy(source, target):
    deadline = time.monotonic() + 60

    def progress(status, remaining, total):
        if remaining and time.monotonic() > deadline:
            raise TimeoutError("SQLite backup exceeded 60 seconds")

    source.backup(target, pages=256, progress=progress, sleep=0.05)


def snapshot(path):
    """The backup API includes committed WAL data and produces a standalone database."""
    with store.conn() as source, closing(sqlite3.connect(path)) as target:
        _copy(source, target)


def _schema(c):
    return [tuple(r) for r in c.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_master "
        "WHERE name NOT GLOB 'sqlite_*' ORDER BY type, name")]


def restore(path, data_dir, user, ip, origin=None):
    """Called by the sole admitted request; validate and prepare before touching live data."""
    with gate.exclusive():
        if store.running_jobs():
            raise DatabaseError("db_running")
        with open(path, "rb") as f:
            if f.read(16) != b"SQLite format 3\x00":
                raise DatabaseError("db_invalid")
            f.seek(0)
            digest = hashlib.file_digest(f, "sha256").hexdigest()

        with closing(sqlite3.connect(path)) as source:
            source.execute("PRAGMA trusted_schema=OFF")
            deadline = time.monotonic() + 10
            source.set_progress_handler(lambda: int(time.monotonic() > deadline), 10000)
            with source:   # backups from before PostgreSQL change requests existed
                source.executescript(store.PG_REQUEST_SCHEMA)
            with store.conn() as live:
                if _schema(source) != _schema(live):
                    raise DatabaseError("db_schema")
                last_job = live.execute("SELECT coalesce(max(seq), 0) FROM sqlite_sequence WHERE name='job'").fetchone()[0]
            if source.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise DatabaseError("db_invalid")
            admins = source.execute("SELECT roles, pw_hash FROM account WHERE status='active'").fetchall()
            if not any(isinstance(roles, str) and isinstance(pw, str)
                       and "admin" in roles.split(",") and pw.startswith(("scrypt:", "pbkdf2:"))
                       for roles, pw in admins):
                raise DatabaseError("db_no_admin")
            source.set_progress_handler(None, 0)

            # Old cookies must never become valid again after rolling back account versions.
            # Pending approvals and running jobs are historical, never executable after restore.
            with source:
                # Job IDs also name retained PostgreSQL data directories; never reuse known IDs.
                if not source.execute("SELECT 1 FROM sqlite_sequence WHERE name='job'").fetchone():
                    source.execute("INSERT INTO sqlite_sequence(name, seq) VALUES ('job', ?)", (last_job,))
                else:
                    source.execute("UPDATE sqlite_sequence SET seq=max(seq, ?) WHERE name='job'", (last_job,))
                source.execute("UPDATE account SET session_ver=?", (secrets.randbits(62),))
                source.execute("UPDATE job SET status='cancelled', finished_at=?, message=? WHERE status='pending'",
                               (store.now(), "主控台資料已還原，請重新提出復原申請。"))
                source.execute("UPDATE job SET status='interrupted', finished_at=?, message=? WHERE status='running'",
                               (store.now(), "主控台資料已還原，請確認叢集實際狀態。"))
                source.execute("UPDATE pg_request SET status='cancelled', secret='', finished_at=?, decided_note=? "
                               "WHERE status='pending'", (store.now(), "主控台資料已還原，請重新提出申請。"))
                source.execute("UPDATE pg_request SET status='failed', secret='', finished_at=?, message='pg_failed' "
                               "WHERE status='running'", (store.now(),))
                source.execute("UPDATE job_step SET status='failed', note=? WHERE status='running'",
                               ("主控台資料已還原。",))
                source.execute("UPDATE job_step SET status='skipped' WHERE status='pending' AND job_id IN "
                               "(SELECT id FROM job WHERE status IN ('cancelled', 'interrupted'))")
                source.execute("INSERT INTO audit_log(at, user, ip, action, target, detail) VALUES (?,?,?,?,?,?)",
                               (store.now(), user, ip, "sqlite_restore", "pitr-console.db",
                                json.dumps({"sha256": digest, "before_restore": BEFORE_RESTORE,
                                            **({"source": origin} if origin else {})})))

            # Keep the latest pre-restore snapshot, replacing it only after a complete backup.
            with tempfile.TemporaryDirectory(dir=data_dir, prefix="sqlite-before-") as tmp:
                before = Path(tmp) / "before.db"
                snapshot(before)
                os.chmod(before, 0o600)
                os.replace(before, Path(data_dir) / BEFORE_RESTORE)
            # SQLite commits the replacement atomically, including when the live DB uses WAL.
            with store.conn() as live:
                _copy(source, live)
