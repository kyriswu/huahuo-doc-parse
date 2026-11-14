import hashlib
import io
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import oss2
from service.oss_resources import ResourceStore, resource_uuid


SOURCE = "11111111-1111-4111-8111-111111111111"
RUN = "22222222-2222-4222-8222-222222222222"


class Bucket:
    def __init__(self):
        self.objects = {}
        self.lock = threading.Lock()
        self.calls = 0
        self.active = self.peak = 0
        self.delay = 0

    def put_object(self, key, data, headers):
        with self.lock:
            self.calls += 1
            if key in self.objects:
                raise oss2.exceptions.ServerError(409, {}, b"<Error><Code>FileAlreadyExists</Code></Error>", {"Code": "FileAlreadyExists"})
            self.active += 1
            self.peak = max(self.peak, self.active)
        time.sleep(self.delay)
        with self.lock:
            self.objects[key] = (data, headers)
            self.active -= 1
        return SimpleNamespace(status=200, etag=hashlib.md5(data).hexdigest())

    def head_object(self, key):
        data, headers = self.objects[key]
        return SimpleNamespace(content_length=len(data), headers=headers, etag=hashlib.md5(data).hexdigest())

    def get_object(self, key):
        return io.BytesIO(self.objects[key][0])


class ResourceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.bucket = Bucket()
        self.env = {"ALIYUN_RAM_ACCESS_KEY_ID": "test", "ALIYUN_RAM_ACCESS_KEY_SECRET": "test",
                    "STORAGE_ALIYUN_OSS_BUCKET": "test", "STORAGE_ALIYUN_OSS_ENDPOINT": "https://oss-cn-beijing.aliyuncs.com",
                    "XBERG_OSS_LEDGER_PATH": str(Path(self.temp.name) / "ledger.sqlite3")}
        self.store = ResourceStore(self.env, bucket_factory=lambda *a, **k: self.bucket)

    def metadata(self, data=b"final jpeg bytes", run=RUN):
        digest = hashlib.sha256(data).hexdigest()
        return {"source_resource_id": SOURCE, "parse_run_id": run,
                "resource_id": resource_uuid(SOURCE, run, "image/jpeg", digest),
                "sha256": digest, "mime_type": "image/jpeg", "format": "jpeg", "original_name": "证书.pdf", "page_number": 19}

    def test_fixed_uuid_mapping_matches_rust_vector(self):
        self.assertEqual(resource_uuid(SOURCE, RUN, "image/jpeg", "0" * 64), "f859241e-6425-577b-9c7d-907088e571ba")

    def test_key_has_only_prefix_and_uuid_and_no_suffix(self):
        metadata = self.metadata()
        receipt = self.store.upload(metadata, b"final jpeg bytes")
        self.assertEqual(receipt["object_key"], "huahuo/resources/" + metadata["resource_id"])
        self.assertEqual(self.bucket.objects[receipt["object_key"]][1]["Content-Type"], "image/jpeg")
        self.assertEqual(self.bucket.objects[receipt["object_key"]][1]["x-oss-forbid-overwrite"], "true")
        self.assertEqual(self.store.manifest(RUN)["uploaded_resources"][0]["resource_id"], metadata["resource_id"])

    def test_retry_reuses_only_verified_content_and_durable_manifest(self):
        first = self.store.upload(self.metadata(), b"final jpeg bytes")
        second = self.store.upload(self.metadata(), b"final jpeg bytes")
        self.assertEqual(first["resource_id"], second["resource_id"])
        self.assertTrue(second["reused"])
        reopened = ResourceStore(self.env, bucket_factory=lambda *a, **k: self.bucket)
        self.assertEqual(len(reopened.manifest(RUN, SOURCE)["uploaded_resources"]), 1)

    def test_different_runs_cannot_overwrite_old_resources(self):
        first = self.store.upload(self.metadata(), b"final jpeg bytes")
        second = self.store.upload(self.metadata(run="33333333-3333-4333-8333-333333333333"), b"final jpeg bytes")
        self.assertNotEqual(first["resource_id"], second["resource_id"])
        self.assertEqual(len(self.bucket.objects), 2)

    def test_existing_object_verification_retries_transient_get_failure(self):
        self.store.upload(self.metadata(), b"final jpeg bytes")
        get = self.bucket.get_object
        with patch.object(self.bucket, "get_object", side_effect=[oss2.exceptions.RequestError(OSError("temporary")), get("huahuo/resources/" + self.metadata()["resource_id"])]), patch("service.oss_resources.time.sleep"):
            receipt = self.store.upload(self.metadata(), b"final jpeg bytes")
        self.assertTrue(receipt["reused"])
        self.assertEqual(receipt["retries"], 1)

    def test_existing_object_verification_retries_server_failure(self):
        self.store.upload(self.metadata(), b"final jpeg bytes")
        head = self.bucket.head_object("huahuo/resources/" + self.metadata()["resource_id"])
        transient = oss2.exceptions.ServerError(503, {}, b"", {"Code": "ServiceUnavailable"})
        with patch.object(self.bucket, "head_object", side_effect=[transient, head]), patch("service.oss_resources.time.sleep"):
            receipt = self.store.upload(self.metadata(), b"final jpeg bytes")
        self.assertTrue(receipt["reused"])
        self.assertEqual(receipt["retries"], 1)

    def test_existing_object_verification_stops_after_three_attempts(self):
        metadata = self.metadata()
        key = "huahuo/resources/" + metadata["resource_id"]
        self.bucket.objects[key] = (b"final jpeg bytes", {"Content-Type": "image/jpeg"})
        with patch.object(self.bucket, "get_object", side_effect=oss2.exceptions.RequestError(OSError("temporary"))) as get, patch("service.oss_resources.time.sleep"):
            with self.assertRaises(RuntimeError):
                self.store.upload(metadata, b"final jpeg bytes")
        self.assertEqual(get.call_count, 3)
        self.assertEqual(self.store.manifest(RUN)["uploaded_resources"], [])

    def test_corrupt_existing_object_is_not_reused_or_published(self):
        metadata = self.metadata()
        key = "huahuo/resources/" + metadata["resource_id"]
        self.bucket.objects[key] = (b"wrong jpeg bytes", {"Content-Type": "image/jpeg"})
        with self.assertRaises(RuntimeError):
            self.store.upload(metadata, b"final jpeg bytes")
        self.assertEqual(self.store.manifest(RUN)["uploaded_resources"], [])

    def test_uuid_or_sha_mismatch_is_rejected_before_upload(self):
        metadata = self.metadata()
        metadata["resource_id"] = "33333333-3333-4333-8333-333333333333"
        with self.assertRaises(ValueError):
            self.store.upload(metadata, b"final jpeg bytes")
        self.assertEqual(self.bucket.calls, 0)

    def test_process_upload_concurrency_is_bounded(self):
        self.env["XBERG_OSS_UPLOAD_CONCURRENCY"] = "3"
        store = ResourceStore(self.env, bucket_factory=lambda *a, **k: self.bucket)
        self.bucket.delay = .02
        def upload(index):
            data = str(index).encode()
            return store.upload(self.metadata(data), data)
        with ThreadPoolExecutor(max_workers=12) as pool:
            results = list(pool.map(upload, range(12)))
        self.assertEqual(len(results), 12)
        self.assertLessEqual(self.bucket.peak, 3)

    def test_missing_credentials_do_not_create_storage(self):
        with self.assertRaises(RuntimeError):
            ResourceStore({})


if __name__ == "__main__":
    unittest.main()
