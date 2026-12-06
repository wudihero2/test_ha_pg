"""Exercise real SQLite snapshots and the admin-only HTTP restore boundary."""
import io
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app import auth, database, store
from app.config import Config
from app.restore import RestoreJob
from app.web import create_app


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

        class Settings(Config):
            data_dir = self.tmp.name
            secret_key = "database-tests-only"
            users_file = ""
            bootstrap_admin = "admin"
            bootstrap_password = "admin"

        self.cfg = Settings
        with patch("app.web.make_executor", return_value=SimpleNamespace(clusters=lambda: {})):
            self.app = create_app(Settings)
        self.app.testing = True
        self.client = self.app.test_client()
        auth.update("admin", must_change=False)
        self.sign_in(self.client, "admin")

    def tearDown(self):
        self.assertEqual(database.gate._active, 0)
        self.assertFalse(database.gate._exclusive)

    def sign_in(self, client, user):
        with client.session_transaction() as session:
            session.update(user=user, ver=auth.get(user).session_ver, csrf="test-csrf")

    def download(self, client=None, previous=False):
        response = (client or self.client).post("/database/backup", data={
            "csrf": "test-csrf", "source": "before" if previous else "current"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        payload = response.data
        self.assertEqual(len(payload), response.content_length)
        response.close()
        return payload

    def upload(self, data, client=None, **fields):
        return (client or self.client).post("/database/restore", data={
            "csrf": "test-csrf", "confirm": "restore", "backup": (io.BytesIO(data), "backup.db"), **fields})

    def altered(self, data, sql):
        path = Path(self.tmp.name) / "fixture.db"
        path.write_bytes(data)
        with closing(sqlite3.connect(path)) as c, c:
            c.executescript(sql)
        return path.read_bytes()

    def query(self, data, sql):
        path = Path(self.tmp.name) / "read.db"
        path.write_bytes(data)
        with closing(sqlite3.connect(path)) as c:
            return c.execute(sql).fetchall()

    def test_initial_password_and_existing_accounts(self):
        self.assertEqual(Config.bootstrap_password, "admin")
        self.assertTrue(auth.verify_password(auth.get("admin"), "admin"))
        auth.set_password("admin", "AlreadyChanged!123")
        auth.init(self.cfg)
        self.assertTrue(auth.verify_password(auth.get("admin"), "AlreadyChanged!123"))
        with store.conn() as c:
            c.execute("DELETE FROM account")
        auth.init(self.cfg)
        self.assertTrue(auth.get("admin").must_change)
        self.assertTrue(auth.verify_password(auth.get("admin"), "admin"))

    def test_lab_admin_password(self):
        line = next(line for line in (Path(__file__).parents[1] / "lab/users.lab.txt").read_text().splitlines()
                    if line.startswith("admin:"))
        from werkzeug.security import check_password_hash
        self.assertTrue(check_password_hash(line.split(":", 3)[3], "admin"))

    def test_only_admin_can_view_download_or_restore(self):
        anonymous = self.app.test_client()
        self.assertEqual(anonymous.get("/database").status_code, 302)
        for role in ("viewer", "requester", "approver", "breakglass"):
            with self.subTest(role=role):
                auth.create(role, "Test-password!123", [role], ["*"], must_change=False)
                client = self.app.test_client()
                self.sign_in(client, role)
                self.assertEqual(client.get("/database").status_code, 403)
                self.assertEqual(client.post("/database/backup", data={"csrf": "test-csrf"}).status_code, 403)
                self.assertEqual(self.upload(b"bad", client).status_code, 403)
                self.assertNotIn(b'href="/database"', client.get("/account").data)

    def test_page_and_csrf_and_confirmation(self):
        page = self.client.get("/database")
        self.assertEqual(page.status_code, 200)
        self.assertIn("平台備份與還原", page.text)
        self.assertEqual(self.client.post("/database/backup").status_code, 400)
        self.assertEqual(self.upload(b"bad", csrf="wrong").status_code, 400)
        self.assertEqual(self.upload(b"bad", confirm="").status_code, 400)
        self.assertEqual(self.client.post("/database/restore", data={
            "csrf": "test-csrf", "confirm": "restore"}).status_code, 400)

    def test_snapshot_includes_wal_and_audit(self):
        with store.conn() as c:
            c.execute("PRAGMA journal_mode=WAL")
        with closing(sqlite3.connect(Path(self.tmp.name) / "pitr-console.db")) as keep_wal:
            keep_wal.execute("SELECT count(*) FROM account").fetchone()
            auth.update("admin", display="WAL snapshot")
            data = self.download()
        self.assertEqual(self.query(data, "PRAGMA integrity_check"), [("ok",)])
        self.assertEqual(self.query(data, "SELECT display FROM account"), [("WAL snapshot",)])
        self.assertEqual(self.query(data, "SELECT action FROM audit_log ORDER BY id DESC LIMIT 1"),
                         [("sqlite_backup",)])

    def test_invalid_uploads_preserve_data(self):
        good = self.download()
        bad_sqlite = self.altered(good, "CREATE TABLE unrelated(x TEXT);")
        extra_trigger = self.altered(good, "CREATE TRIGGER surprise AFTER UPDATE ON account BEGIN "
                                           "DELETE FROM job; END;")
        hidden_trigger = self.altered(good, "CREATE TRIGGER sqliteDanger AFTER UPDATE ON account BEGIN "
                                            "DELETE FROM job; END;")
        no_admin = self.altered(good, "UPDATE account SET roles='viewer';")
        malformed_admin = self.altered(good, "UPDATE account SET roles=X'0102';")
        for data in (b"not sqlite", good[:512], bad_sqlite, extra_trigger, hidden_trigger, no_admin, malformed_admin):
            with self.subTest(size=len(data)):
                self.assertEqual(self.upload(data).status_code, 400)
                self.assertTrue(auth.verify_password(auth.get("admin"), "admin"))
                self.assertFalse((Path(self.tmp.name) / database.BEFORE_RESTORE).exists())

    def test_oversized_file_rejected(self):
        with patch.object(database, "MAX_UPLOAD", 8):
            self.assertEqual(self.upload(b"123456789").status_code, 413)
        original = self.app.config["MAX_CONTENT_LENGTH"]
        self.app.config["MAX_CONTENT_LENGTH"] = 100
        try:
            self.assertEqual(self.upload(b"x" * 200).status_code, 413)
        finally:
            self.app.config["MAX_CONTENT_LENGTH"] = original

    def test_restore_rewinds_data_invalidates_sessions_and_preserves_before(self):
        old_client = self.app.test_client()
        self.sign_in(old_client, "admin")
        auth.update("admin", display="At backup")
        pending = store.create_job("one", "admin", "latest", "", "", "one-0", True, ["restore"])
        running = store.create_job("two", "admin", "latest", "", "", "two-0", True, ["restore"], emergency=True)
        store.set_step(running, "restore", "running")
        backup = self.download()
        store.finish_job(running, "succeeded")
        auth.set_password("admin", "Newer-password!123")
        auth.update("admin", display="Before restore")
        self.sign_in(self.client, "admin")
        with store.conn() as c:
            c.execute("PRAGMA journal_mode=WAL")
        response = self.upload(backup)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.location, "/login")
        self.assertEqual(auth.get("admin").display, "At backup")
        self.assertTrue(auth.verify_password(auth.get("admin"), "admin"))
        self.assertEqual(store.get_job(pending)[0]["status"], "cancelled")
        self.assertEqual(store.get_job(running)[0]["status"], "interrupted")
        self.assertFalse(store.approve(pending, "someone"))
        self.assertEqual(self.client.get("/database").status_code, 302)
        self.assertEqual(old_client.get("/database").status_code, 302)
        self.assertIn("平台資料已還原", self.client.get("/login").text)
        self.sign_in(self.client, "admin")
        before = self.download(previous=True)
        self.assertEqual(self.query(before, "SELECT display FROM account"), [("Before restore",)])
        self.assertEqual(store.audit_page(1, 10, "sqlite_restore")[0], 1)
        with store.conn() as c:
            self.assertEqual(c.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            with self.assertRaises(sqlite3.IntegrityError):
                c.execute("DELETE FROM audit_log")
        fresh = self.app.test_client()
        fresh.get("/login")
        with fresh.session_transaction() as session:
            csrf = session["csrf"]
        self.assertEqual(fresh.post("/login", data={
            "user": "admin", "password": "admin", "csrf": csrf}).status_code, 302)
        self.assertEqual(fresh.get("/database").status_code, 200)

    def test_restore_does_not_reuse_job_ids(self):
        backup = self.download()
        latest = store.create_job("one", "admin", "latest", "", "", "node", True, [])
        store.decide(latest, "admin", "cancelled")
        self.assertEqual(self.upload(backup).status_code, 302)
        next_job = store.create_job("one", "admin", "latest", "", "", "node", True, [])
        self.assertGreater(next_job, latest)

    def test_running_job_or_inflight_request_blocks_restore(self):
        backup = self.download()
        jid = store.create_job("one", "admin", "latest", "", "", "one-0", True, [], emergency=True)
        self.assertEqual(self.upload(backup).status_code, 409)
        store.finish_job(jid, "succeeded")
        self.assertTrue(database.gate.enter())
        try:
            self.assertEqual(self.upload(backup).status_code, 409)
        finally:
            database.gate.leave()
        self.assertFalse((Path(self.tmp.name) / database.BEFORE_RESTORE).exists())

    def test_requests_wait_out_maintenance_and_health_stays_available(self):
        backup = self.download()
        started, release = threading.Event(), threading.Event()
        result = []
        original = database.snapshot

        def paused_snapshot(path):
            started.set()
            if not release.wait(5):
                raise TimeoutError("test timed out")
            original(path)

        def upload():
            result.append(self.upload(backup).status_code)

        with patch.object(database, "snapshot", side_effect=paused_snapshot):
            worker = threading.Thread(target=upload)
            worker.start()
            try:
                self.assertTrue(started.wait(5))
                other = self.app.test_client()
                self.assertEqual(other.get("/database").status_code, 503)
                self.assertEqual(other.post("/login").status_code, 503)
                self.assertEqual(other.get("/healthz").status_code, 200)
            finally:
                release.set()
                worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(result, [302])

    def test_worker_remains_counted_after_job_finished_and_on_exception(self):
        entered, release = threading.Event(), threading.Event()
        job = RestoreJob(SimpleNamespace(name="test"), self.cfg, 1, "latest", "", "", "node", True, "admin")

        def run():
            entered.set()
            release.wait(5)

        with patch.object(job, "run", side_effect=run):
            worker = job.start()
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(self.upload(self.download()).status_code, 409)
            finally:
                release.set()
                worker.join(5)
        with patch("app.restore.threading.Thread.start", side_effect=RuntimeError("cannot start")):
            with self.assertRaises(RuntimeError):
                job.start()

    def test_pre_restore_backup_failure_leaves_live_data_unchanged(self):
        backup = self.download()
        auth.update("admin", display="Still live")
        with patch.object(database, "snapshot", side_effect=OSError("disk full")):
            self.assertEqual(self.upload(backup).status_code, 500)
        self.assertEqual(auth.get("admin").display, "Still live")
        self.assertEqual(self.client.get("/database").status_code, 200)


if __name__ == "__main__":
    unittest.main()
