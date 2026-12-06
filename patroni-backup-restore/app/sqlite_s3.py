"""Request-scoped S3 transfers; no credentials are persisted or included in errors."""
import hashlib
import re
import ssl
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import certifi
import urllib3
from minio import Minio
from minio.error import InvalidResponseError, S3Error, ServerError

from .database import MAX_UPLOAD

MAX_LISTED = 200
MAX_SCANNED = 1000
SUFFIXES = (".db", ".sqlite", ".sqlite3")


class StorageError(Exception):
    def __init__(self, key, status=400):
        super().__init__(key)
        self.key, self.status = key, status


def location(bucket, prefix):
    bucket = bucket.strip()
    prefix = prefix.strip().strip("/")
    if (not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", bucket)
            or ".." in bucket or re.fullmatch(r"\d+\.\d+\.\d+\.\d+", bucket)):
        raise StorageError("db_s3_bad_bucket")
    if (len(prefix.encode("utf-8")) > 512 or "\\" in prefix
            or any(ord(c) < 32 or ord(c) == 127 for c in prefix)
            or any(p in (".", "..") for p in prefix.split("/"))):
        raise StorageError("db_s3_bad_prefix")
    return bucket, prefix + "/" if prefix else ""


@contextmanager
def connect(cfg, form):
    if not cfg.sqlite_s3_endpoint:
        raise StorageError("db_s3_disabled")
    endpoint = urlsplit(cfg.sqlite_s3_endpoint)
    if (endpoint.scheme != "https" or not endpoint.hostname or endpoint.username or endpoint.password
            or endpoint.path not in ("", "/") or endpoint.query or endpoint.fragment):
        raise StorageError("db_s3_config", 503)
    access, secret, token = (form.get(k, "") for k in ("access_key", "secret_key", "session_token"))
    if not access or not secret or len(access) > 256 or len(secret) > 1024 or len(token) > 4096:
        raise StorageError("db_s3_credentials")
    http = None
    try:
        http = urllib3.PoolManager(
            timeout=urllib3.Timeout(connect=5, read=30),
            retries=urllib3.Retry(total=0, redirect=0),
            cert_reqs=ssl.CERT_REQUIRED, ca_certs=cfg.sqlite_s3_ca_file or certifi.where())
        client = Minio(endpoint.netloc, access_key=access, secret_key=secret, session_token=token or None,
                       secure=True, region=cfg.sqlite_s3_region, http_client=http)
        yield BackupStore(client)
    except S3Error as e:
        if e.code in ("AccessDenied", "InvalidAccessKeyId", "SignatureDoesNotMatch", "ExpiredToken", "InvalidToken"):
            raise StorageError("db_s3_denied", 403) from None
        if e.code == "NoSuchBucket":
            raise StorageError("db_s3_no_bucket") from None
        if e.code in ("NoSuchKey", "NoSuchVersion", "PreconditionFailed"):
            raise StorageError("db_s3_changed", 409) from None
        raise StorageError("db_s3_failed", 502) from None
    except (urllib3.exceptions.HTTPError, InvalidResponseError, ServerError):
        raise StorageError("db_s3_connection", 502) from None
    except ValueError:
        raise StorageError("db_s3_config", 503) from None
    finally:
        if http:
            http.clear()


class BackupStore:
    def __init__(self, client):
        self.client = client

    def upload(self, bucket, prefix, path):
        length = Path(path).stat().st_size
        if length > MAX_UPLOAD:
            raise StorageError("db_too_large", 413)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        key = f"{prefix}pitr-console-{stamp}-{uuid4().hex[:12]}.db"
        with open(path, "rb") as f:
            digest = hashlib.file_digest(f, "sha256").hexdigest()
            f.seek(0)
            self.client.put_object(bucket, key, f, length, content_type="application/vnd.sqlite3",
                                   metadata={"pitr-sha256": digest}, num_parallel_uploads=1)
        return key

    def list(self, bucket, prefix):
        files, truncated = [], False
        deadline = time.monotonic() + 30
        for scanned, obj in enumerate(self.client.list_objects(bucket, prefix=prefix, recursive=True), 1):
            if scanned > MAX_SCANNED or time.monotonic() > deadline:
                truncated = True
                break
            if (obj.is_dir or not obj.object_name.startswith(prefix) or not obj.object_name.endswith(SUFFIXES)
                    or not obj.etag or not 0 < obj.size <= MAX_UPLOAD):
                continue
            if len(files) == MAX_LISTED:
                truncated = True
                break
            files.append({"key": obj.object_name, "size": obj.size, "etag": obj.etag,
                          "modified": obj.last_modified.isoformat() if obj.last_modified else ""})
        files.sort(key=lambda item: (item["modified"], item["key"]), reverse=True)
        return files, truncated

    def download(self, bucket, prefix, key, etag, path):
        if (not key.startswith(prefix) or not key.endswith(SUFFIXES) or len(key.encode("utf-8")) > 1024
                or any(ord(c) < 32 or ord(c) == 127 for c in key)
                or not re.fullmatch(r"[A-Za-z0-9-]{1,128}", etag)):
            raise StorageError("db_s3_choose")
        response = self.client.get_object(bucket, key, request_headers={"If-Match": f'"{etag}"'})
        try:
            if int(response.headers.get("Content-Length", 0)) > MAX_UPLOAD:
                raise StorageError("db_too_large", 413)
            digest, length = hashlib.sha256(), 0
            deadline = time.monotonic() + 60
            with open(path, "wb") as f:
                for chunk in response.stream(64 * 1024):
                    length += len(chunk)
                    if length > MAX_UPLOAD:
                        raise StorageError("db_too_large", 413)
                    if time.monotonic() > deadline:
                        raise StorageError("db_s3_connection", 502)
                    digest.update(chunk)
                    f.write(chunk)
            expected = response.headers.get("x-amz-meta-pitr-sha256")
            if expected and expected != digest.hexdigest():
                raise StorageError("db_s3_checksum")
        finally:
            response.close()
            response.release_conn()
