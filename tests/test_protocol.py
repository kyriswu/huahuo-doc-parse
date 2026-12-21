import asyncio
import json
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from service.api import ConsumingResponse, create_app
from service.inputs import inspect_document
from service.config import Settings
from service.pool import WorkerProcessExited

CONTEXT = {"source_resource_id": "11111111-1111-4111-8111-111111111111",
           "parse_run_id": "22222222-2222-4222-8222-222222222222"}


class FakePool:
    def __init__(self, settings):
        self.settings = settings

    async def start(self):
        pass

    async def close(self):
        pass

    def health(self):
        return {"ready": True, "workers": [], "queued_chunks": 0}

    async def execute(self, task, cancelled):
        text = Path(task["path"]).read_text()
        if text == "BLOCK":
            await cancelled.wait()
            raise asyncio.CancelledError
        return {"pages": [{"page_number": 1, "content": text, "tables": [], "assets": []}],
                "metrics": {"ocr_calls": 0, "ocr_regions": 0, "layout_pages": 0, "native_fast_pages": 1}}


def settings_for(root, **values):
    return Settings(data_dir=root / "data", temp_dir=root / "tmp", workers=1, threads=1,
                    layout_batch_size=1, chunk_pages=1, warmup=False, callback_retry_delays=(.01, .01), **values)


def payload(text="完整正文 ALPHA", **values):
    return {"inputs": [{"text": text}], "file_contexts": [CONTEXT], **values}


def wait_state(client, job, check=lambda value: value["result_state"] == "available"):
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        response = client.get("/jobs/" + job)
        assert response.status_code == 200
        value = response.json()
        if check(value):
            return value
        time.sleep(.01)
    raise AssertionError("Job state did not reach the expected condition")


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(settings_for(tmp_path), pool_factory=FakePool)) as value:
        yield value


def submit(client, body=None):
    response = client.post("/extract-async", json=body or payload())
    assert response.status_code == 202, response.text
    return response.json()["job_id"]


def test_pod_identity_fences_submission_and_observation_after_replacement(tmp_path):
    pod_uid = str(uuid.uuid4())
    with TestClient(create_app(settings_for(tmp_path, pod_uid=pod_uid, node_name="cn-beijing.10.0.0.1"),
                               pool_factory=FakePool)) as client:
        ready = client.get("/ready").json()
        assert ready["pod_uid"] == pod_uid
        assert ready["node_name"] == "cn-beijing.10.0.0.1"
        old = {"X-Docling-Pod-UID": str(uuid.uuid4())}
        current = {"X-Docling-Pod-UID": pod_uid}
        job = str(uuid.uuid4())
        path = f"/jobs/{job}"
        deadline = int(time.time() * 1000) + 30_000
        assert client.put(path, params={"submit_before": deadline}, json=payload(), headers=old).status_code == 412
        assert client.get(path, params={"submit_before": deadline}, headers=current).status_code == 404
        assert client.get(path, params={"submit_before": deadline - 60_000}, headers=old).status_code == 412
        assert client.post("/extract-async", json=payload(), headers=old).status_code == 412
        assert client.put(path, params={"submit_before": deadline}, json=payload(), headers=current).status_code == 202
        wait_state(client, job)
        assert client.get(path + "/result", headers=old).status_code == 412
        assert client.get(path + "/result", headers=current).status_code == 200
        assert client.get("/jobs/" + submit(client)).status_code == 200


def test_incomplete_office_is_an_indexed_permanent_error_without_converting_it(tmp_path):
    import base64
    import io
    from zipfile import ZipFile

    data = io.BytesIO()
    with ZipFile(data, "w") as archive:
        archive.writestr("[Content_Types].xml", "fixture")
    with TestClient(create_app(settings_for(tmp_path), pool_factory=FakePool)) as client:
        body = {"inputs": [{"data_base64": base64.b64encode(data.getvalue()).decode(), "filename": "bad.docx"},
                           {"text": "Other input survives"}], "file_contexts": [CONTEXT, CONTEXT]}
        job = submit(client, body)
        assert wait_state(client, job)["state"] == "completed"
        result = client.get(f"/jobs/{job}/result").json()["result"]
        assert result["results"][0]["input_index"] == 1
        assert result["errors"][0] == {"input_index": 0, "error": "ValueError",
            "code": "DOCUMENT_EXTRACTION_INPUT_INVALID", "stage": "input", "retryable": False,
            "message": "Input document is invalid"}
        assert client.get(f"/jobs/{job}/result").status_code == 410


def test_unknown_conversion_exception_is_safe_retryable_and_file_scoped(tmp_path):
    class FailingPool(FakePool):
        async def execute(self, task, cancelled):
            if Path(task["path"]).read_text() == "BAD":
                raise ValueError("SECRET RAW PROVIDER TEXT")
            return await super().execute(task, cancelled)

    with TestClient(create_app(settings_for(tmp_path), pool_factory=FailingPool)) as client:
        response = client.post("/extract", json={"inputs": [{"text": "BAD"}, {"text": "good"}],
                                              "file_contexts": [CONTEXT, CONTEXT]})
        result = response.json()
        assert result["summary"]["results"] == 1 and result["summary"]["errors"] == 1
        assert result["errors"][0]["code"] == "DOCUMENT_EXTRACTION_CONVERSION_FAILED"
        assert result["errors"][0]["retryable"] is True
        assert "SECRET" not in response.text


@pytest.mark.parametrize("integrity", [False, True])
def test_storage_failure_has_its_own_classification_and_publishes_no_result(tmp_path, integrity):
    import hashlib

    class AssetPool(FakePool):
        async def execute(self, task, cancelled):
            result = await super().execute(task, cancelled)
            image = Path(task["path"]).with_suffix(".jpg")
            image.write_bytes(b"fixture image")
            result["pages"][0]["assets"] = [{"path": str(image), "token": "unused",
                "sha256": hashlib.sha256(image.read_bytes()).hexdigest(), "mime_type": "image/jpeg",
                "format": "jpeg", "page_number": 1, "image_index": 0}]
            return result

    class FailingStore:
        def upload(self, metadata, data):
            if integrity:
                return {"resource_id": "wrong", "sha256": metadata["sha256"]}
            raise RuntimeError("PRIVATE PROVIDER DETAIL")

    with TestClient(create_app(settings_for(tmp_path), pool_factory=AssetPool, store=FailingStore())) as client:
        job = submit(client)
        assert wait_state(client, job)["state"] == "completed"
        response = client.get(f"/jobs/{job}/result")
        result = response.json()["result"]
        expected = "RESOURCE_INTEGRITY_FAILED" if integrity else "STORAGE_FAILED"
        assert result["results"] == []
        assert result["errors"][0]["code"] == "DOCUMENT_EXTRACTION_" + expected
        assert result["errors"][0]["stage"] == "storage"
        assert result["errors"][0]["retryable"] is not integrity
        assert "PRIVATE" not in response.text
        assert client.get(f"/jobs/{job}/result").status_code == 410


def test_sync_and_ordered_batch(client):
    body = {"inputs": [{"text": "第一份"}, {"text": "second"}], "file_contexts": [CONTEXT, CONTEXT]}
    response = client.post("/extract", json=body)
    assert response.status_code == 200
    value = response.json()
    assert value["summary"] == {"inputs": 2, "results": 2, "errors": 0,
                                "remote_urls": 0, "pages_crawled": 0, "documents_downloaded": 0}
    assert [v["content"].strip() for v in value["results"]] == ["第一份", "second"]
    for result in value["results"]:
        metrics = result["metadata"]["additional"]["metrics"]
        assert 0 < metrics["parse_wall_seconds"] <= metrics["wall_seconds"]
        assert metrics["publish_wall_seconds"] == 0
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("count", [25, 200, 201, 350, 2001])
def test_pdf_dispatch_covers_the_whole_file_within_the_technical_limit(tmp_path, count):
    import io
    from contextlib import closing
    import pypdfium2 as pdfium
    from reportlab.pdfgen.canvas import Canvas

    pdf = io.BytesIO()
    canvas = Canvas(pdf)
    for page in range(1, count + 1):
        canvas.drawString(40, 750, f"sample-page-{page:04d}")
        canvas.showPage()
    canvas.save()
    dispatched = []

    class PagePool(FakePool):
        async def execute(self, task, cancelled):
            pages = []
            with pdfium.PdfDocument(task["path"]) as document:
                for number in range(task["start"], task["end"] + 1):
                    dispatched.append(number)
                    with closing(document[number - 1]) as page, closing(page.get_textpage()) as text:
                        pages.append({"page_number": number, "content": text.get_text_range(), "tables": [], "assets": []})
            return {"pages": pages, "metrics": {}}

    with TestClient(create_app(settings_for(tmp_path), pool_factory=PagePool)) as client:
        files = {"files": ("sample.pdf", pdf.getvalue(), "application/pdf")}
        form = {"file_contexts": json.dumps([CONTEXT])}
        response = client.post("/extract", files=files, data=form)
        if count > 2000:
            assert response.status_code == 400
            assert not dispatched
            return
        assert response.status_code == 200, response.text
        result = response.json()["results"][0]
        assert result["metadata"]["pages"] == {"total_count": count, "returned_count": count, "unit_type": "page"}
        assert dispatched == list(range(1, count + 1))
        assert f"sample-page-{count:04d}" in result["content"]


@pytest.mark.parametrize("count", [25, 201])
def test_presentation_covers_all_declared_slides_and_rejects_an_incomplete_result(tmp_path, count):
    from zipfile import ZipFile
    from pptx import Presentation
    from pptx.util import Inches

    presentation = Presentation()
    for index in range(1, count + 1):
        slide = presentation.slides.add_slide(presentation.slide_layouts[6])
        slide.shapes.add_textbox(Inches(1), Inches(1), Inches(2), Inches(1)).text = f"sample-slide-{index:04d}"
    order = presentation.slides._sldIdLst
    order.insert(0, order[-1])
    full = tmp_path / "full.pptx"
    presentation.save(full)
    with ZipFile(full, "a") as archive:
        archive.writestr("ppt/slides/slide9999.xml", archive.read("ppt/slides/slide1.xml"))
    assert inspect_document(full, ".pptx", Settings()) == count

    class SlidePool(FakePool):
        async def execute(self, task, cancelled):
            assert (task["start"], task["end"]) == (1, count)
            return {"pages": [{"page_number": i, "content": slide.shapes[0].text, "tables": [], "assets": []}
                              for i, slide in enumerate(Presentation(task["path"]).slides, 1)], "metrics": {}}

    class MissingSlidePool(SlidePool):
        async def execute(self, task, cancelled):
            output = await super().execute(task, cancelled)
            output["pages"].pop()
            return output

    files = {"files": ("full.pptx", full.read_bytes())}
    form = {"file_contexts": json.dumps([CONTEXT])}
    with TestClient(create_app(settings_for(tmp_path), pool_factory=SlidePool)) as client:
        result = client.post("/extract", files=files, data=form).json()["results"][0]
        assert result["metadata"]["pages"]["returned_count"] == count
        assert result["content"].split()[0] == f"sample-slide-{count:04d}"
        assert result["content"].split()[-1] == f"sample-slide-{count - 1:04d}"
    with TestClient(create_app(settings_for(tmp_path), pool_factory=MissingSlidePool)) as client:
        result = client.post("/extract", files=files, data=form).json()
        assert result["summary"]["errors"] == 1
        assert not result["results"]


def test_status_and_head_do_not_consume_but_get_does(client):
    job = submit(client)
    state = wait_state(client, job)
    assert "result" not in state
    response = client.head(f"/jobs/{job}/result")
    assert response.status_code == 200 and not response.content
    assert client.get(f"/jobs/{job}").json()["result_state"] == "available"
    response = client.get(f"/jobs/{job}/result")
    assert response.json()["result"]["results"][0]["content"].strip() == "完整正文 ALPHA"
    assert response.headers["cache-control"] == "no-store"
    assert client.get(f"/jobs/{job}/result").status_code == 410
    assert client.post(f"/jobs/{job}/ack").status_code == 200
    assert client.post(f"/jobs/{job}/ack").json()["result_cleared"]


def test_worker_exit_remains_an_actionable_file_error_and_other_inputs_survive(tmp_path):
    class ExitingPool(FakePool):
        async def execute(self, task, cancelled):
            if Path(task["path"]).read_text() == "CRASH":
                raise WorkerProcessExited(123, -11, task)
            return await super().execute(task, cancelled)

    with TestClient(create_app(settings_for(tmp_path), pool_factory=ExitingPool)) as client:
        body = {"inputs": [{"text": "CRASH"}, {"text": "Other input survives"}],
                "file_contexts": [CONTEXT, CONTEXT]}
        job = submit(client, body)
        state = wait_state(client, job)
        assert state["state"] == "completed"
        response = client.get(f"/jobs/{job}/result")
        assert response.status_code == 200
        result = response.json()["result"]
        assert result["summary"]["results"] == 1 and result["summary"]["errors"] == 1
        assert result["results"][0]["input_index"] == 1
        error = result["errors"][0]
        assert error["error"] == "WorkerProcessExited" and error["input_index"] == 0
        assert error["worker"] == {"worker_pid": 123, "exit_code": -11, "signal": "SIGSEGV",
                                   "page_range": [1, 1], "job_id": job, "input_index": 0}
        assert "CRASH" not in error["message"] and str(tmp_path) not in error["message"]
        assert client.get(f"/jobs/{job}/result").status_code == 410


def test_pending_result_ack_and_cancel(client):
    job = submit(client, payload("BLOCK"))
    wait_state(client, job, lambda value: value["state"] == "running")
    assert client.get(f"/jobs/{job}/result").status_code == 409
    assert client.post(f"/jobs/{job}/ack").status_code == 409
    assert client.post(f"/jobs/{job}/cancel").status_code == 200
    value = wait_state(client, job)
    assert value["state"] == "cancelled"
    assert client.get(f"/jobs/{job}/result").json()["result"]["errors"][0]["error"] == "Cancelled"


@pytest.mark.parametrize("change", [
    {"file_contexts": []}, {"file_contexts": [{**CONTEXT, "parse_run_id": "bad"}]},
    {"config": {"device": "cuda"}}, {"config": {"ocr_enabled": "false"}},
    {"config": {"table_mode": "light"}}, {"config": {"page_range": [2, 1]}},
    {"inputs": [{"url": "http://localhost/private"}]},
])
def test_invalid_inputs_and_legacy_gpu_options_rejected(client, change):
    response = client.post("/extract", json=payload(**change))
    assert response.status_code == 400


def test_sync_callback_is_rejected(client):
    assert client.post("/extract", json=payload(callback_url="http://127.0.0.1:1")).status_code == 400


def test_duplicate_multipart_metadata_rejected(client):
    response = client.post("/extract", files=[("files", ("a.txt", b"alpha", "text/plain")),
        ("file_contexts", (None, json.dumps([CONTEXT]))), ("file_contexts", (None, json.dumps([CONTEXT])))])
    assert response.status_code == 400


def test_multipart_context_order_and_actual_content(client):
    second = {**CONTEXT, "source_resource_id": str(uuid.uuid4())}
    response = client.post("/extract", files=[("files", ("a.txt", b"first", "text/plain")),
        ("files", ("b.txt", "第二份".encode(), "text/plain"))],
        data={"file_contexts": json.dumps([CONTEXT, second])})
    assert response.status_code == 200
    results = response.json()["results"]
    assert [r["source_resource_id"] for r in results] == [CONTEXT["source_resource_id"], second["source_resource_id"]]
    assert [r["content"].strip() for r in results] == ["first", "第二份"]


def test_unconsumed_results_have_no_ttl_and_apply_backpressure(tmp_path):
    with TestClient(create_app(settings_for(tmp_path, max_jobs=1, receipt_ttl_seconds=.1), pool_factory=FakePool)) as client:
        job = submit(client)
        wait_state(client, job)
        time.sleep(.15)
        assert client.get(f"/jobs/{job}").json()["result_state"] == "available"
        assert client.post("/extract-async", json=payload()).status_code == 429
        assert client.post(f"/jobs/{job}/ack").status_code == 200
        other = submit(client)
        assert other != job
        time.sleep(.15)
        assert client.get(f"/jobs/{job}").status_code == 404


def test_identified_submission_is_queryable_and_idempotent(tmp_path):
    with TestClient(create_app(settings_for(tmp_path, max_jobs=1, receipt_ttl_seconds=.1), pool_factory=FakePool)) as client:
        job = str(uuid.uuid4())
        path = f"/jobs/{job}?submit_before={time.time_ns() // 1_000_000 + 120_000}"
        assert client.get(path).json() == {"job_id": job, "state": "missing"}
        assert client.put(path, json=payload("first")).json() == {"job_id": job}
        # A lost receipt can be found without uploading the document again.
        assert client.get(path).json()["job_id"] == job
        assert client.put(path, json=payload("second")).json() == {"job_id": job}
        wait_state(client, job)
        result = client.get(f"/jobs/{job}/result").json()["result"]
        assert result["results"][0]["content"].strip() == "first"
        time.sleep(.15)
        assert client.put(path, json=payload("third")).json() == {"job_id": job}
        assert client.get(path).json()["result_state"] == "consumed"
        assert client.app.state.manager.reservations == 0


def test_expired_submission_cannot_accept_a_delayed_upload(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from service import api

    entered, proceed = threading.Event(), threading.Event()
    real_parse = api.parse_request
    clock = time.time_ns() // 1_000_000

    async def delayed_parse(*args):
        entered.set()
        assert await asyncio.to_thread(proceed.wait, 4)
        return await real_parse(*args)

    monkeypatch.setattr(api, "parse_request", delayed_parse)
    monkeypatch.setattr(api, "time", SimpleNamespace(time_ns=lambda: clock * 1_000_000))
    with TestClient(create_app(settings_for(tmp_path, max_jobs=1), pool_factory=FakePool)) as client:
        job = str(uuid.uuid4())
        path = f"/jobs/{job}?submit_before={clock + 120_000}"
        with ThreadPoolExecutor(max_workers=1) as executor:
            first = executor.submit(client.put, path, json=payload())
            try:
                assert entered.wait(4)
                assert client.get(path).status_code == 202
                assert client.put(path, json=payload()).json() == {"job_id": job, "state": "submitting"}
                clock += 120_001
                assert client.get(path).status_code == 410
            finally:
                proceed.set()
            assert first.result(timeout=4).status_code == 410
        assert client.put(path, json=payload()).status_code == 410
        assert client.get(path).json() == {"job_id": job, "state": "submission_expired"}
        assert not client.app.state.manager.jobs
        assert not client.app.state.manager.submitting
        assert client.app.state.manager.reservations == 0


def test_request_size_limit(tmp_path):
    with TestClient(create_app(settings_for(tmp_path, max_request_bytes=1024), pool_factory=FakePool)) as client:
        assert client.post("/extract", json=payload("x" * 2000)).status_code == 413


def test_local_resource_queries_validate_ids(client):
    assert client.get("/parse-runs/bad/resources").status_code == 400
    assert client.get("/parse-runs/" + CONTEXT["parse_run_id"] + "/resources").json()["uploaded_resources"] == []
    assert client.get("/resources/../../etc/passwd").status_code == 404


def test_openapi_contains_multipart_json_and_consumption_contract(client):
    value = client.get("/openapi.json").json()
    content = value["paths"]["/extract-async"]["post"]["requestBody"]["content"]
    assert "files" in content["multipart/form-data"]["schema"]["properties"]
    assert "callback_url" in content["multipart/form-data"]["schema"]["properties"]
    assert content["application/json"]["schema"]["$ref"].endswith("JsonRequest")
    assert "410" in value["paths"]["/jobs/{job_id}/result"]["get"]["responses"]
    assert "ParseOptions" in value["components"]["schemas"]


def test_failed_response_write_does_not_consume():
    class Manager:
        consumed = False

        def consume(self, *_):
            self.consumed = True

    manager = Manager()
    response = ConsumingResponse({"result": "full"}, manager, None)

    async def send(_):
        raise OSError("client disconnected")

    with pytest.raises(OSError):
        asyncio.run(response({"type": "http", "method": "GET"}, None, send))
    assert not manager.consumed


@pytest.fixture
def receiver():
    class Receiver(BaseHTTPRequestHandler):
        messages = []
        statuses = [204]

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            self.messages.append((body, dict(self.headers)))
            status = self.statuses[min(len(self.messages) - 1, len(self.statuses) - 1)]
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield Receiver, f"http://127.0.0.1:{server.server_port}/callback"
    server.shutdown()
    server.server_close()
    thread.join()


def test_callback_retries_identical_full_batch_then_consumes(tmp_path, receiver):
    handler, url = receiver
    handler.statuses = [500, 204]
    with TestClient(create_app(settings_for(tmp_path, callback_allowed_hosts="127.0.0.1"), pool_factory=FakePool)) as client:
        job = submit(client, {"inputs": [{"text": "first"}, {"text": "second"}], "file_contexts": [CONTEXT, CONTEXT], "callback_url": url})
        state = wait_state(client, job, lambda value: value["callback"]["state"] == "delivered")
        assert state["result_state"] == "consumed" and state["callback"]["attempts"] == 2
        assert len(handler.messages) == 2 and handler.messages[0][0] == handler.messages[1][0]
        event = json.loads(handler.messages[0][0])
        assert event["event"] == "extraction.completed" and event["result"]["summary"]["inputs"] == 2
        assert [r["content"].strip() for r in event["result"]["results"]] == ["first", "second"]
        assert handler.messages[0][1]["X-Xberg-Event-Id"] == event["event_id"]
        assert client.get(f"/jobs/{job}/result").status_code == 410


def test_failed_callback_retains_result_until_ack(tmp_path, receiver):
    handler, url = receiver
    handler.statuses = [503]
    with TestClient(create_app(settings_for(tmp_path, callback_allowed_hosts="127.0.0.1"), pool_factory=FakePool)) as client:
        job = submit(client, payload(callback_url=url))
        state = wait_state(client, job, lambda value: value["callback"]["state"] == "failed")
        assert len(handler.messages) == 3 and state["state"] == "completed" and state["result_state"] == "available"
        assert client.post(f"/jobs/{job}/ack").json()["callback"]["state"] == "stopped"


@pytest.mark.parametrize("url,allowed", [("http://127.0.0.1:1234/", ""),
    ("http://169.254.169.254/latest/", "169.254.169.254"),
    ("http://100.100.100.200/latest/", "100.100.100.200"), ("file:///etc/passwd", "")])
def test_callback_destination_restrictions(tmp_path, url, allowed):
    with TestClient(create_app(settings_for(tmp_path, callback_allowed_hosts=allowed), pool_factory=FakePool)) as client:
        assert client.post("/extract-async", json=payload(callback_url=url)).status_code == 400
