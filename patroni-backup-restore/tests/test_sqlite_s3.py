"""Real SQLite HTTP flows with deterministic S3 transport and credential-leak checks."""
import hashlib
import io
import json
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from minio.error import S3Error

from app import auth, database, sqlite_s3, store
from app.web import create_app
import test_database as fixtures


def s3_error(code, message="remote failure"):
    return S3Error(response=None, code=code, message=message, resource="/resource", request_id="request", host_id="host")


class Response:
    def __init__(self, data, metadata):
        self.data = data
        self.headers = {"Content-Length": str(len(data)), "x-amz-meta-pitr-sha256": metadata["pitr-sha256"]}
        self.closed = self.released = False

    def stream(self, size):
        for offset in range(0, len(self.data), size):
            yield self.data[offset:offset + size]

    def close(self):
        self.closed = True

    def release_conn(self):
        self.released = True


class FakeMinio:
    def __init__(self):
        self.objects = {}
        self.last_response = None
        self.last_if_match = None

    def put_object(self, bucket, key, stream, length, **kwargs):
        data = stream.read()
        assert len(data) == length
        self.objects[(bucket, key)] = (data, kwargs["metadata"], hashlib.md5(data).hexdigest())

    def list_objects(self, bucket, prefix, recursive):
        for (b, key), (data, metadata, etag) in sorted(self.objects.items()):
            if b == bucket and key.startswith(prefix):
                yield SimpleNamespace(object_name=key, size=len(data), etag=etag, is_dir=False,
                                      last_modified=datetime(2026, 12, 5, tzinfo=timezone.utc))

    def get_object(self, bucket, key, request_headers):
        data, metadata, etag = self.objects[(bucket, key)]
        self.last_if_match = request_headers["If-Match"]
        if self.last_if_match != f'"{etag}"':
            raise s3_error("PreconditionFailed")
        self.last_response = Response(data, metadata)
        return self.last_response


class S3Tests(unittest.TestCase):
    sign_in = fixtures.DatabaseTests.sign_in
    tearDown = fixtures.DatabaseTests.tearDown

    def setUp(self):
        fixtures.DatabaseTests.setUp(self)
        self.cfg.sqlite_s3_endpoint = "https://minio.example.test:9000"
        self.cfg.sqlite_s3_bucket = "console-backups"
        self.cfg.sqlite_s3_prefix = "sqlite/"
        self.cfg.env_label = "LAB"
        self.remote = FakeMinio()
        patcher = patch("app.sqlite_s3.Minio", return_value=self.remote)
        self.constructor = patcher.start()
        self.addCleanup(patcher.stop)
        self.credentials = {"access_key": "fixture-access-key-unique", "secret_key": "fixture-secret-key-unique",
                            "session_token": "fixture-session-token-unique"}

    def post(self, operation, client=None, **fields):
        return (client or self.client).post("/database/minio/" + operation, data={
            "csrf": "test-csrf", "bucket": "console-backups", "prefix": "sqlite/", **self.credentials, **fields})

    def save(self):
        response = self.post("backup")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        listed = self.post("list")
        self.assertEqual(listed.status_code, 200, listed.text)
        return listed.json["files"][0]

    def restore(self, item):
        return self.post("restore", object_key=item["key"], etag=item["etag"], confirm="restore")

    def test_backup_list_restore_and_credentials_not_persisted(self):
        auth.update("admin", display="At backup")
        item = self.save()
        auth.update("admin", display="After backup")
        response = self.restore(item)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json, {"redirect": "/login"})
        self.assertEqual(auth.get("admin").display, "At backup")
        self.assertEqual(self.client.get("/database").status_code, 302)
        self.assertTrue(self.remote.last_response.closed and self.remote.last_response.released)
        self.assertEqual(self.remote.last_if_match, f'"{item["etag"]}"')
        self.assertTrue((Path(self.tmp.name) / database.BEFORE_RESTORE).exists())
        events = store.audit_page(1, 100, "sqlite_restore")[1]
        self.assertEqual(json.loads(events[0]["detail"])["source"],
                         {"type": "minio", "bucket": "console-backups", "key": item["key"]})
        with self.client.session_transaction() as session:
            cookie_data = str(dict(session))
        for credential in self.credentials.values():
            self.assertNotIn(credential, response.text + cookie_data + str(events))
            for path in Path(self.tmp.name).rglob("*"):
                if path.is_file():
                    self.assertNotIn(credential.encode(), path.read_bytes())
            self.assertNotIn(credential.encode(), self.remote.objects[("console-backups", item["key"])][0])

    def test_all_actions_require_admin_csrf_and_credentials(self):
        auth.create("viewer", "viewer-password-123", ["viewer"], ["*"], must_change=False)
        viewer = self.app.test_client()
        self.sign_in(viewer, "viewer")
        for op in ("backup", "list", "restore"):
            self.assertEqual(self.post(op, client=viewer).status_code, 403)
            self.assertEqual(self.post(op, csrf="wrong").status_code, 400)
            self.assertEqual(self.post(op, access_key="", confirm="restore").status_code, 400)
        self.constructor.assert_not_called()

    def test_endpoint_is_fixed_https_and_ca_verified(self):
        self.assertEqual(self.post("list", endpoint="https://attacker.invalid").status_code, 200)
        args, kwargs = self.constructor.call_args
        self.assertEqual(args[0], "minio.example.test:9000")
        self.assertTrue(kwargs["secure"])
        self.assertEqual(kwargs["region"], "us-east-1")
        self.assertEqual(kwargs["session_token"], self.credentials["session_token"])
        http = kwargs["http_client"]
        self.assertEqual(http.connection_pool_kw["cert_reqs"], 2)
        self.assertEqual(http.connection_pool_kw["retries"].redirect, 0)
        for endpoint in ("http://minio.test", "https://user:password@minio.test", "https://minio.test/path"):
            self.cfg.sqlite_s3_endpoint = endpoint
            self.assertEqual(self.post("list").status_code, 503)

    def test_plain_http_blocked_and_spoofed_proxy_header_ignored(self):
        self.cfg.env_label = "PROD"
        page = self.client.get("/database")
        self.assertIn("請透過 HTTPS", page.text)
        self.assertIn("<fieldset disabled>", page.text)
        response = self.client.post("/database/minio/list", headers={"X-Forwarded-Proto": "https"}, data={
            "csrf": "test-csrf", "bucket": "console-backups", **self.credentials})
        self.assertEqual(response.status_code, 400)
        self.constructor.assert_not_called()

    def test_explicit_trusted_proxy_supports_https_ingress(self):
        self.cfg.env_label, self.cfg.proxy_hops = "PROD", 1
        with patch("app.web.make_executor", return_value=SimpleNamespace(clusters=lambda: {})):
            app = create_app(self.cfg)
        client = app.test_client()
        self.sign_in(client, "admin")
        response = client.post("/database/minio/list", headers={"X-Forwarded-Proto": "https"}, data={
            "csrf": "test-csrf", "bucket": "console-backups", **self.credentials})
        self.assertEqual(response.status_code, 200)

    def test_safe_errors_do_not_echo_keys_or_remote_messages(self):
        leaked = " ".join(self.credentials.values())
        for code, status in (("AccessDenied", 403), ("NoSuchBucket", 400), ("InternalError", 502)):
            with patch.object(self.remote, "list_objects", side_effect=s3_error(code, leaked)):
                response = self.post("list")
            self.assertEqual(response.status_code, status)
            for secret in self.credentials.values():
                self.assertNotIn(secret, response.text)
                self.assertNotIn(secret, str(store.audit_page(1, 100)))

    def test_invalid_location_and_key_outside_prefix(self):
        for fields in ({"bucket": ""}, {"bucket": "BAD BUCKET"}, {"prefix": "../elsewhere"}, {"prefix": "x\\y"}):
            self.assertEqual(self.post("list", **fields).status_code, 400)
        self.constructor.assert_not_called()
        for key in ("other/backup.db", "sqlite2/backup.db", "sqlite/file.txt"):
            self.assertEqual(self.post("restore", object_key=key, etag="a" * 32, confirm="restore").status_code, 400)

    def test_list_is_bounded_and_filters_types(self):
        for index in range(205):
            self.remote.put_object("console-backups", f"sqlite/{index:04}.db", io.BytesIO(b"x"), 1,
                                   metadata={"pitr-sha256": hashlib.sha256(b"x").hexdigest()})
        data = self.post("list").json
        self.assertEqual(len(data["files"]), 200)
        self.assertTrue(data["truncated"])
        self.remote.objects.clear()
        self.remote.put_object("console-backups", "sqlite/a<script>.db", io.BytesIO(b"x"), 1, metadata={})
        self.remote.put_object("console-backups", "sqlite/a.txt", io.BytesIO(b"x"), 1, metadata={})
        self.assertEqual([item["key"] for item in self.post("list").json["files"]], ["sqlite/a<script>.db"])

    def test_changed_object_and_bad_etag_are_rejected(self):
        item = self.save()
        data, metadata, _ = self.remote.objects[("console-backups", item["key"])]
        self.remote.objects[("console-backups", item["key"])] = (data, metadata, "different")
        self.assertEqual(self.restore(item).status_code, 409)
        item["etag"] = "bad\r\nInjected: yes"
        self.assertEqual(self.restore(item).status_code, 400)
        self.assertFalse((Path(self.tmp.name) / database.BEFORE_RESTORE).exists())

    def test_checksum_corrupt_sqlite_and_size_fail_without_restore(self):
        item = self.save()
        data, _, etag = self.remote.objects[("console-backups", item["key"])]
        for content, metadata in ((data, {"pitr-sha256": "bad"}),
                                  (b"not sqlite", {"pitr-sha256": hashlib.sha256(b"not sqlite").hexdigest()})):
            self.remote.objects[("console-backups", item["key"])] = (content, metadata, etag)
            self.assertEqual(self.restore(item).status_code, 400)
            self.assertTrue(self.remote.last_response.closed)
        self.remote.objects[("console-backups", item["key"])] = (data, {"pitr-sha256": hashlib.sha256(data).hexdigest()}, etag)
        with patch.object(sqlite_s3, "MAX_UPLOAD", 10):
            self.assertEqual(self.restore(item).status_code, 413)
        self.assertFalse((Path(self.tmp.name) / database.BEFORE_RESTORE).exists())
        self.assertTrue(auth.verify_password(auth.get("admin"), "admin"))

    def test_stream_limit_even_without_content_length(self):
        item = self.save()
        original = self.remote.get_object
        def get(*args, **kwargs):
            response = original(*args, **kwargs)
            response.headers.pop("Content-Length")
            return response
        with patch.object(self.remote, "get_object", side_effect=get), patch.object(sqlite_s3, "MAX_UPLOAD", 10):
            self.assertEqual(self.restore(item).status_code, 413)
        self.assertTrue(self.remote.last_response.closed and self.remote.last_response.released)

    def test_running_job_and_confirmation_block_before_remote_read(self):
        item = self.save()
        self.assertEqual(self.post("restore", object_key=item["key"], etag=item["etag"]).status_code, 400)
        store.create_job("demo", "admin", "latest", "", "", "node", True, [], emergency=True)
        self.assertEqual(self.restore(item).status_code, 409)
        self.assertIsNone(self.remote.last_response)

    def test_large_request_rejected_and_forms_never_echo_credentials(self):
        self.assertEqual(self.post("list", secret_key="x" * 17000).status_code, 413)
        page = self.client.get("/database", query_string=self.credentials)
        self.assertEqual(page.status_code, 200)
        self.assertIn("從 MinIO 選擇", page.text)
        for secret in self.credentials.values():
            self.assertNotIn(secret, page.text)
        self.constructor.assert_not_called()


if __name__ == "__main__":
    unittest.main()
