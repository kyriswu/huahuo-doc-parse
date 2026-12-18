"""Publish a KBIMAGE only after storage has acknowledged its final JPEG bytes."""
from __future__ import annotations

import asyncio
import hashlib
import os
import sqlite3
import uuid
from pathlib import Path
from xml.sax.saxutils import quoteattr

import orjson

from .oss_resources import ResourceStore, resource_uuid
from .errors import FileFailure, ResourceIdentityError


class LocalStore:
    """Explicit local development backend, with durable receipts; never labeled OSS."""
    def __init__(self, root):
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        self.ledger = root / "ledger.sqlite3"
        with sqlite3.connect(self.ledger) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE IF NOT EXISTS uploads (run TEXT, source TEXT, resource TEXT, receipt TEXT, PRIMARY KEY(run,source,resource))")

    def upload(self, metadata, data):
        digest = hashlib.sha256(data).hexdigest()
        source, run, resource = (metadata[k] for k in ("source_resource_id", "parse_run_id", "resource_id"))
        if not data or digest != metadata["sha256"] or resource != resource_uuid(source, run, metadata["mime_type"], digest):
            raise ResourceIdentityError("Resource identity/content mismatch")
        path = self.root / resource
        reused = path.exists()
        if reused:
            if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                raise ResourceIdentityError("Stored resource content mismatch")
        else:
            tmp = self.root / (resource + "." + uuid.uuid4().hex + ".part")
            with tmp.open("wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, path)
        receipt = {**metadata, "uuid": resource, "storage_backend": "local", "object_key": resource,
                   "reference": "/resources/" + resource, "bytes": len(data), "reused": reused}
        with sqlite3.connect(self.ledger, timeout=10) as db:
            db.execute("INSERT OR REPLACE INTO uploads VALUES (?,?,?,?)", (run, source, resource, orjson.dumps(receipt).decode()))
        return receipt

    def manifest(self, run, source=None):
        run = str(uuid.UUID(run))
        with sqlite3.connect(self.ledger, timeout=10) as db:
            if source:
                rows = db.execute("SELECT receipt FROM uploads WHERE run=? AND source=? ORDER BY resource LIMIT 10001", (run, str(uuid.UUID(source))))
            else:
                rows = db.execute("SELECT receipt FROM uploads WHERE run=? ORDER BY source,resource LIMIT 10001", (run,))
            receipts = [orjson.loads(row[0]) for row in rows]
        if len(receipts) > 10000:
            raise ValueError("Resource manifest exceeds the query limit")
        return {"parse_run_id": run, "uploaded_resources": receipts}


class Publisher:
    def __init__(self, settings, store=None):
        self.settings = settings
        self.slots = asyncio.Semaphore(settings.upload_concurrency)
        if store is not None:
            self.store = store
        elif settings.storage == "oss":
            env = dict(os.environ, XBERG_OSS_LEDGER_PATH=str(settings.data_dir / "oss-ledger.sqlite3"),
                       XBERG_OSS_UPLOAD_CONCURRENCY=str(settings.upload_concurrency))
            self.store = ResourceStore(env)
        else:
            self.store = LocalStore(settings.data_dir / "resources")

    async def publish(self, asset, context, original_name):
        source, run = context["source_resource_id"], context["parse_run_id"]
        metadata = {k: asset[k] for k in ("sha256", "mime_type", "format", "page_number")}
        resource = resource_uuid(source, run, asset["mime_type"], asset["sha256"])
        metadata.update(source_resource_id=source, parse_run_id=run, resource_id=resource, original_name=original_name)
        async with self.slots:
            data = await asyncio.to_thread(Path(asset["path"]).read_bytes)
            try:
                receipt = await asyncio.to_thread(self.store.upload, metadata, data)
            except ResourceIdentityError as error:
                raise FileFailure("RESOURCE_INTEGRITY_FAILED") from error
        if receipt["resource_id"] != resource or receipt["sha256"] != asset["sha256"]:
            raise FileFailure("RESOURCE_INTEGRITY_FAILED")
        location = str(uuid.uuid5(uuid.UUID(source), f"docling-image:{asset['page_number']}:{asset['image_index']}:{asset['sha256']}"))
        text = asset["ocr_text"].replace("]]>", "]]]]><![CDATA[>")
        tag = (f"<KBIMAGE id={quoteattr(location)} page={quoteattr(str(asset['page_number']))} "
               f"ocr_status={quoteattr(asset['ocr_status'])} role=\"image\" uuid={quoteattr(resource)}>"
               f"<![CDATA[{text}]]></KBIMAGE>")
        image = {k: v for k, v in asset.items() if k not in {"path", "token", "ocr_text"}}
        image.update(resource_id=resource, uuid=resource, coordinate_system="points_top_left", origin="top_left")
        return image, receipt, tag
