"""Single API owner for CPU parse workers, result consumption and OSS resources."""
from __future__ import annotations

import asyncio
import shutil
import tempfile
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import orjson
from fastapi import FastAPI, HTTPException, Request
from fastapi.openapi.utils import get_openapi
from fastapi.responses import FileResponse, Response

from .adapter import MIMES
from .config import ParseOptions, Settings
from .inputs import JsonRequest, parse_request
from .jobs import AdmissionFull, JobManager
from .pool import WorkerPool
from .storage import LocalStore, Publisher

HEALTH_STATE = Path("/tmp/docling-cpu-health.json")


class JsonResponse(Response):
    media_type = "application/json"

    def render(self, content):
        return orjson.dumps(content)


class ConsumingResponse(JsonResponse):
    def __init__(self, content, manager, job):
        super().__init__(content, headers={"Cache-Control": "no-store"})
        self.manager, self.job = manager, job

    async def __call__(self, scope, receive, send):
        # A failed/incomplete ASGI response must never consume the retained body.
        await super().__call__(scope, receive, send)
        self.manager.consume(self.job, "result")


class BodyLimit:
    def __init__(self, app, maximum):
        self.app, self.maximum = app, maximum

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        for key, value in scope.get("headers", []):
            if key == b"content-length":
                try:
                    if int(value) > self.maximum:
                        return await JsonResponse({"detail": "Request body exceeds DOCLING_MAX_REQUEST_BYTES"}, status_code=413)(scope, receive, send)
                except ValueError:
                    return await JsonResponse({"detail": "Invalid Content-Length"}, status_code=400)(scope, receive, send)
        total = 0

        async def limited_receive():
            nonlocal total
            message = await receive()
            if message["type"] == "http.request":
                total += len(message.get("body", b""))
                if total > self.maximum:
                    raise HTTPException(413, "Request body exceeds DOCLING_MAX_REQUEST_BYTES")
            return message
        await self.app(scope, limited_receive, send)


class PodIdentity:
    def __init__(self, app, pod_uid):
        self.app = app
        self.pod_uid = str(pod_uid).encode() if pod_uid is not None else None

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            expected = dict(scope.get("headers", [])).get(b"x-docling-pod-uid")
            if expected is not None and expected != self.pod_uid:
                return await JsonResponse({"detail": "Docling pod changed"}, status_code=412)(scope, receive, send)
        await self.app(scope, receive, send)


def create_app(settings=None, pool_factory=WorkerPool, store=None):
    settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(app):
        HEALTH_STATE.unlink(missing_ok=True)
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        settings.temp_dir.mkdir(parents=True, exist_ok=True)
        if pool_factory is WorkerPool:
            from scripts.prepare_models import verify
            manifest = Path(__file__).resolve().parents[1] / "model-manifest.json"
            await asyncio.to_thread(verify, settings.model_dir, manifest)
        publisher = Publisher(settings, store)
        pool = pool_factory(settings)
        manager = JobManager(settings, pool, publisher)
        app.state.manager, app.state.pool, app.state.publisher = manager, pool, publisher
        try:
            await pool.start()
            await manager.start()
            HEALTH_STATE.write_bytes(orjson.dumps({"port": settings.port}))
            yield
        finally:
            HEALTH_STATE.unlink(missing_ok=True)
            await manager.close()
            await pool.close()

    app = FastAPI(title="Docling CPU native-first extraction", version="1.0.0",
                  default_response_class=JsonResponse, lifespan=lifespan)
    app.add_middleware(BodyLimit, maximum=settings.max_request_bytes)
    app.add_middleware(PodIdentity, pod_uid=settings.pod_uid)

    multipart = {"type": "object", "required": ["files", "file_contexts"], "properties": {
        "files": {"type": "array", "items": {"type": "string", "format": "binary"}},
        "file_contexts": {"type": "string", "description": "JSON array of ordered source_resource_id / parse_run_id UUID objects"},
        "config": {"type": "string", "description": "JSON object following ParseOptions"}}}

    def body_schema(asynchronous):
        schema = {**multipart, "properties": dict(multipart["properties"])}
        if asynchronous:
            schema["properties"]["callback_url"] = {"type": "string", "format": "uri"}
        return {"requestBody": {"required": True, "content": {
            "multipart/form-data": {"schema": schema},
            "application/json": {"schema": {"$ref": "#/components/schemas/JsonRequest"}}}}}

    def openapi():
        if app.openapi_schema:
            return app.openapi_schema
        api = get_openapi(title=app.title, version=app.version, routes=app.routes)
        components = api.setdefault("components", {}).setdefault("schemas", {})
        for name, model in (("JsonRequest", JsonRequest), ("ParseOptions", ParseOptions)):
            schema = model.model_json_schema(ref_template="#/components/schemas/{model}")
            components.update(schema.pop("$defs", {}))
            components[name] = schema
        components["JsonRequest"]["properties"]["config"] = {"$ref": "#/components/schemas/ParseOptions"}
        app.openapi_schema = api
        return api

    app.openapi = openapi

    def manager():
        return app.state.manager

    def find_job(key):
        job = manager().get(key)
        if job is None:
            raise HTTPException(404, "Unknown or expired job")
        return job

    @app.get("/health")
    async def health():
        return {"status": "ok", "engine": "docling-cpu", "provider": "cpu"}

    @app.get("/ready")
    async def ready():
        status = app.state.pool.health()
        if settings.pod_uid is not None:
            status = {**status, "pod_uid": str(settings.pod_uid), "node_name": settings.node_name}
        return JsonResponse(status, status_code=200 if status["ready"] else 503)

    @app.get("/info")
    async def info():
        return {"engine": "docling", "version": "2.80.0", "provider": "cpu", "formats": MIMES,
                "workers": settings.workers, "threads_per_worker": settings.threads,
                "layout_batch_size": settings.layout_batch_size, "chunk_pages": settings.chunk_pages,
                "table_mode": settings.table_mode, "ocr": "rapidocr-onnx-cpu-embedded-regions",
                "filter_pdf_watermarks": settings.filter_pdf_watermarks,
                "ocr_dpi": settings.ocr_dpi, "precision": settings.precision, "storage": settings.storage,
                "job_owner": "single_instance", "restart_persistent_jobs": False}

    def validate_submission(job_id, submit_before):
        try:
            if str(uuid.UUID(job_id)) != job_id or submit_before > time.time_ns() // 1_000_000 + 300_000:
                raise ValueError
        except ValueError:
            raise HTTPException(400, "Invalid submission identity or deadline") from None

    def submission_status(job_id, submit_before):
        job = manager().get(job_id)
        if job is not None:
            return JsonResponse(job.status(), headers={"Cache-Control": "no-store"})
        # After this deadline even an upload already in flight cannot create a job.
        if submit_before <= time.time_ns() // 1_000_000:
            state, code = "submission_expired", 410
        elif job_id in manager().submitting:
            state, code = "submitting", 202
        else:
            state, code = "missing", 404
        return JsonResponse({"job_id": job_id, "state": state}, status_code=code,
                            headers={"Cache-Control": "no-store"})

    async def submit(request, asynchronous, job_id=None, submit_before=None):
        if job_id is not None:
            status = submission_status(job_id, submit_before)
            if status.status_code == 200:
                return JsonResponse({"job_id": job_id}, status_code=202, headers={"Location": "/jobs/" + job_id})
            if status.status_code != 404:
                return status
        try:
            manager().reserve()
        except AdmissionFull:
            raise HTTPException(429, "Extraction admission or retained-result capacity is full", headers={"Retry-After": "5"}) from None
        if job_id is not None:
            manager().submitting.add(job_id)
        directory = None
        job = None
        try:
            directory = Path(tempfile.mkdtemp(prefix="job-", dir=settings.temp_dir))
            files, contexts, options, target = await parse_request(request, settings, directory, asynchronous)
            # There is no await between this fence and publishing the job to GET.
            if job_id is not None and submit_before <= time.time_ns() // 1_000_000:
                return submission_status(job_id, submit_before)
            job = manager().submit(directory, files, contexts, options, target, job_id, submit_before)
        finally:
            if job_id is not None:
                manager().submitting.discard(job_id)
            if job is None:
                manager().release()
                if directory is not None:
                    await asyncio.to_thread(shutil.rmtree, directory, True)
        if asynchronous:
            return JsonResponse({"job_id": job.id}, status_code=202, headers={"Location": "/jobs/" + job.id})
        await job.done.wait()
        return ConsumingResponse(job.result, manager(), job)

    @app.post("/extract", openapi_extra=body_schema(False), responses={400: {"description": "Invalid CPU configuration or inputs"}, 413: {"description": "Request size limit"}, 429: {"description": "Admission full"}})
    async def extract(request: Request):
        return await submit(request, False)

    @app.post("/extract-async", status_code=202, openapi_extra=body_schema(True), responses={400: {"description": "Invalid inputs or callback destination"}, 429: {"description": "Admission full"}})
    async def extract_async(request: Request):
        return await submit(request, True)

    @app.put("/jobs/{job_id}", status_code=202, openapi_extra=body_schema(True))
    async def submit_identified(job_id: str, submit_before: int, request: Request):
        validate_submission(job_id, submit_before)
        return await submit(request, True, job_id, submit_before)

    @app.get("/jobs/{job_id}")
    @app.head("/jobs/{job_id}", include_in_schema=False)
    async def status(job_id: str, submit_before: int | None = None):
        if submit_before is not None:
            validate_submission(job_id, submit_before)
            return submission_status(job_id, submit_before)
        return JsonResponse(find_job(job_id).status(), headers={"Cache-Control": "no-store"})

    @app.get("/jobs/{job_id}/result", responses={404: {"description": "Unknown job"}, 409: {"description": "Pending"}, 410: {"description": "Consumed"}})
    @app.head("/jobs/{job_id}/result", include_in_schema=False)
    async def result(job_id: str, request: Request):
        job = find_job(job_id)
        if job.result_state == "consumed":
            return JsonResponse({"detail": "Result has been consumed", **job.status()}, status_code=410, headers={"Cache-Control": "no-store"})
        if job.result_state != "available":
            return JsonResponse({"detail": "Result is not ready", **job.status()}, status_code=409, headers={"Cache-Control": "no-store"})
        response = ConsumingResponse({**job.status(), "result": job.result}, manager(), job)
        if request.method == "HEAD":
            return Response(b"", headers={"Content-Length": str(len(response.body)), "Cache-Control": "no-store"}, media_type="application/json")
        return response

    @app.post("/jobs/{job_id}/ack")
    async def ack(job_id: str):
        job = find_job(job_id)
        try:
            return JsonResponse(manager().consume(job, "ack"), headers={"Cache-Control": "no-store"})
        except ValueError:
            raise HTTPException(409, "Result is not ready") from None

    @app.post("/jobs/{job_id}/cancel")
    @app.delete("/jobs/{job_id}")
    async def cancel(job_id: str):
        return JsonResponse(manager().cancel(find_job(job_id)), headers={"Cache-Control": "no-store"})

    @app.get("/parse-runs/{parse_run_id}/resources")
    async def resources(parse_run_id: str, source_resource_id: str | None = None):
        try:
            value = await asyncio.to_thread(app.state.publisher.store.manifest, parse_run_id, source_resource_id)
            return JsonResponse(value, headers={"Cache-Control": "no-store"})
        except ValueError:
            raise HTTPException(400, "Invalid UUID or manifest query limit exceeded") from None

    @app.get("/resources/{resource_id}")
    async def local_resource(resource_id: str):
        store = app.state.publisher.store
        if not isinstance(store, LocalStore):
            raise HTTPException(404, "Local resources are disabled")
        try:
            path = store.root / str(uuid.UUID(resource_id))
        except ValueError:
            raise HTTPException(400, "Invalid resource UUID") from None
        if not path.is_file():
            raise HTTPException(404, "Unknown resource")
        return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "no-store"})

    return app


app = create_app()
