import io
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from docling.backend import pypdfium2_backend as upstream
from docling.datamodel.base_models import InputFormat
from docling.datamodel.document import InputDocument

from service import pdf_backend
from tests.test_quality import watermarked_pdf


class OwnedLock:
    """Observe ownership without changing the backend's non-reentrant lock."""

    def __init__(self):
        self.lock = threading.Lock()
        self.owner = None

    def __enter__(self):
        self.lock.acquire()
        self.owner = threading.get_ident()

    def __exit__(self, *args):
        self.owner = None
        self.lock.release()

    def owned(self):
        return self.owner == threading.get_ident()


@pytest.fixture
def native_lock(monkeypatch):
    lock = OwnedLock()
    monkeypatch.setattr(pdf_backend, "pypdfium2_lock", lock)
    monkeypatch.setattr(upstream, "pypdfium2_lock", lock)
    return lock


def document(filter_watermarks):
    class Backend(pdf_backend.WatermarkPdfDocumentBackend):
        pass

    Backend.filter_watermarks = filter_watermarks
    return InputDocument(path_or_stream=io.BytesIO(watermarked_pdf("INTERNAL COPY")),
                         filename="lifetime.pdf", format=InputFormat.PDF, backend=Backend)._backend


def observe_close(handle, label, lock, events):
    original = handle._fin_info.close_func

    def close(*args, **kwargs):
        events.append((label, lock.owned()))
        return original(*args, **kwargs)

    handle._fin_info.close_func = close


@pytest.mark.parametrize("filter_watermarks", [False, True])
@pytest.mark.parametrize("load_text", [False, True])
def test_unload_closes_native_handles_under_lock_despite_retained_references(
        native_lock, filter_watermarks, load_text):
    backend = document(filter_watermarks)
    events = []
    try:
        page = backend.load_page(0)
        if load_text:
            assert any("Actual contract" in cell.text for cell in page.get_text_cells())
        native_page, native_text = page._ppage, page.text_page
        observe_close(native_page, "page", native_lock, events)
        if native_text is not None:
            observe_close(native_text, "text", native_lock, events)
        page.unload()
        # Holding a wrapper in a traceback must not postpone its native release
        # until arbitrary-thread garbage collection. Close text before the page.
        assert native_page.raw is None
        assert native_text is None or native_text.raw is None
        expected = [("text", True), ("page", True)] if load_text else [("page", True)]
        assert events == expected
        page.unload()
        assert events == expected
    finally:
        backend.unload()


def test_pipeline_thread_cannot_release_pages_while_another_thread_uses_pdfium(native_lock):
    backend = document(False)
    events, started = [], threading.Event()
    try:
        page = backend.load_page(0)
        list(page.get_text_cells())
        observe_close(page.text_page, "text", native_lock, events)
        observe_close(page._ppage, "page", native_lock, events)

        def unload():
            started.set()
            page.unload()

        with ThreadPoolExecutor(max_workers=1) as executor:
            with native_lock:
                future = executor.submit(unload)
                assert started.wait(2)
            future.result(timeout=2)
        assert events == [("text", True), ("page", True)]
    finally:
        backend.unload()


def test_watermark_filter_failure_closes_page_before_releasing_lock(native_lock, monkeypatch):
    backend = document(True)
    events, retained = [], []

    def fail(page):
        retained.append(page)
        observe_close(page, "page", native_lock, events)
        raise ValueError("filter failure")

    monkeypatch.setattr(pdf_backend, "remove_repeated_watermarks", fail)
    try:
        with pytest.raises(ValueError, match="filter failure"):
            backend.load_page(0)
        assert retained[0].raw is None
        assert events == [("page", True)]
    finally:
        backend.unload()
