"""UUID-addressed OSS resources and an acknowledged-upload ledger for KB output."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import sqlite3
import threading
import time
import uuid
from pathlib import Path

import oss2

from .errors import FileFailure, ResourceIdentityError


def resource_uuid(source, run, mime, digest):
    name = json.dumps(["resource-v1", mime, digest], separators=(",", ":"))
    versioned = json.dumps(["kb-markdown-v1", str(uuid.UUID(source)), name], separators=(",", ":"))
    return str(uuid.uuid5(uuid.UUID(run), versioned))


class ResourceStore:
    def __init__(self, environment=None, bucket_factory=oss2.Bucket):
        self.env = dict(os.environ if environment is None else environment)
        # The KB protocol has one AK naming convention, supplied by service environment.
        access = self.env.get("ALIYUN_RAM_ACCESS_KEY_ID")
        secret = self.env.get("ALIYUN_RAM_ACCESS_KEY_SECRET")
        if not access or not secret:
            raise RuntimeError("ALIYUN_RAM_ACCESS_KEY_ID and ALIYUN_RAM_ACCESS_KEY_SECRET are required")
        endpoint = self.env.get("STORAGE_ALIYUN_OSS_ENDPOINT", "https://oss-cn-beijing-internal.aliyuncs.com").rstrip("/")
        if not endpoint.startswith("https://"):
            raise ValueError("OSS endpoint must use HTTPS")
        self.bucket_name = self.env["STORAGE_ALIYUN_OSS_BUCKET"]
        self.prefix = self.env.get("STORAGE_ALIYUN_OSS_KEY_PREFIX", "").strip("/") or "huahuo/resources"
        self.timeout = int(self.env.get("STORAGE_ALIYUN_OSS_TIMEOUT_MS", "120000")) / 1000
        self.concurrency = min(16, max(1, int(self.env.get("XBERG_OSS_UPLOAD_CONCURRENCY", "8"))))
        self.slots = threading.BoundedSemaphore(self.concurrency)
        self.read_slots = threading.BoundedSemaphore(self.concurrency)
        self.waiters = threading.BoundedSemaphore(self.concurrency + int(self.env.get("XBERG_OSS_MAX_QUEUED_UPLOADS", "32")))
        token = self.env.get("ALIYUN_RAM_SECURITY_TOKEN")
        auth = oss2.StsAuthV4(access, secret, token) if token else oss2.AuthV4(access, secret)
        self.bucket = bucket_factory(auth, endpoint, self.bucket_name, connect_timeout=self.timeout,
                                     region=self.env.get("STORAGE_ALIYUN_OSS_REGION", "cn-beijing"), session=oss2.Session())
        self.ledger = Path(self.env.get("XBERG_OSS_LEDGER_PATH", "/tmp/xberg-oss-resources.sqlite3"))
        self.ledger.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE IF NOT EXISTS uploads (run TEXT, source TEXT, resource TEXT, receipt TEXT, PRIMARY KEY(run,source,resource))")

    def connect(self):
        return sqlite3.connect(self.ledger, timeout=10)

    def manifest(self, run, source=None):
        run = str(uuid.UUID(run))
        with self.connect() as db:
            if source:
                rows = db.execute("SELECT receipt FROM uploads WHERE run=? AND source=? ORDER BY resource LIMIT 10001", (run, str(uuid.UUID(source))))
            else:
                rows = db.execute("SELECT receipt FROM uploads WHERE run=? ORDER BY source,resource LIMIT 10001", (run,))
            objects = [json.loads(row[0]) for row in rows]
        if len(objects) > 10000:
            raise ValueError("Resource manifest exceeds the query limit")
        return {"parse_run_id": run, "uploaded_resources": objects}

    def verify_existing(self, key, digest, length, mime):
        head = self.bucket.head_object(key)
        if head.content_length != length or head.headers.get("Content-Type", head.headers.get("content-type")) != mime:
            raise FileFailure("RESOURCE_INTEGRITY_FAILED")
        # Verify actual stored bytes, not only a caller-controlled metadata hash.
        obj = self.bucket.get_object(key)
        actual, size = hashlib.sha256(), 0
        while True:
            chunk = obj.read(256 * 1024)
            if not chunk:
                break
            actual.update(chunk)
            size += len(chunk)
            if size > length:
                raise FileFailure("RESOURCE_INTEGRITY_FAILED")
        if size != length or actual.hexdigest() != digest:
            raise FileFailure("RESOURCE_INTEGRITY_FAILED")
        return head.etag

    def upload(self, metadata, data):
        started = time.perf_counter()
        source = str(uuid.UUID(metadata["source_resource_id"]))
        run = str(uuid.UUID(metadata["parse_run_id"]))
        resource = str(uuid.UUID(metadata["resource_id"]))
        digest = hashlib.sha256(data).hexdigest()
        mime = metadata["mime_type"]
        if not data or digest != metadata["sha256"] or any(c in mime for c in "\r\n"):
            raise ResourceIdentityError("Invalid resource bytes or content type")
        if resource != resource_uuid(source, run, mime, digest):
            raise ResourceIdentityError("Resource UUID does not match the documented mapping")
        key = self.prefix + "/" + resource
        headers = {
            "Content-Type": mime, "Content-MD5": oss2.utils.content_md5(data),
            "x-oss-forbid-overwrite": "true", "x-oss-meta-sha256": digest,
            "x-oss-meta-resource-id": resource, "x-oss-meta-source-resource-id": source,
            "x-oss-meta-parse-run-id": run,
            "x-oss-meta-original-name-b64": base64.urlsafe_b64encode((metadata.get("original_name") or "").encode()).decode(),
            "x-oss-meta-format": str(metadata.get("format") or ""),
            "x-oss-meta-page-number": str(metadata.get("page_number") or ""),
        }
        retries, reused = 0, False
        with self.slots:
            for attempt in range(3):
                try:
                    try:
                        receipt = self.bucket.put_object(key, data, headers=headers)
                    except oss2.exceptions.ServerError as conflict:
                        if conflict.status != 409:
                            raise
                        # HEAD/GET verification is part of this same bounded
                        # attempt. Transient failures here must also retry;
                        # mismatched content still fails without being reused.
                        etag = self.verify_existing(key, digest, len(data), mime)
                        reused = True
                    else:
                        if receipt.status != 200:
                            raise RuntimeError("OSS PutObject did not return HTTP 200")
                        etag = receipt.etag
                    break
                except oss2.exceptions.ServerError as error:
                    if attempt == 2 or (error.status < 500 and error.status != 429):
                        raise RuntimeError("OSS conditional PutObject failed") from None
                    retries += 1
                    time.sleep(.2 * 2 ** attempt)
                except oss2.exceptions.RequestError:
                    if attempt == 2:
                        raise RuntimeError("OSS upload or content verification transport failed") from None
                    retries += 1
                    time.sleep(.2 * 2 ** attempt)
        result = {"resource_id": resource, "uuid": resource, "bucket": self.bucket_name,
                  "object_key": key, "sha256": digest, "bytes": len(data), "mime_type": mime,
                  "source_resource_id": source, "parse_run_id": run, "original_name": metadata.get("original_name"),
                  "format": metadata.get("format"), "page_number": metadata.get("page_number"),
                  "etag": etag, "reused": reused, "retries": retries,
                  "upload_ms": (time.perf_counter() - started) * 1000}
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO uploads VALUES (?,?,?,?)", (run, source, resource, json.dumps(result)))
        return result
