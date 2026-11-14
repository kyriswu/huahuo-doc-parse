"""Conservative cleanup of tiled, faint, diagonal PDF text watermarks."""
from __future__ import annotations

import ctypes
import math
from collections import defaultdict
from contextlib import closing

import pypdfium2.raw as raw
from docling.backend.pypdfium2_backend import PyPdfiumDocumentBackend, PyPdfiumPageBackend
from docling.utils.locks import pypdfium2_lock


def remove_repeated_watermarks(page):
    """Edit only the backend's in-memory page, never the uploaded PDF file.

    Require several independent signals. In particular, ordinary body text,
    opaque chart labels and a single diagonal stamp must remain untouched.
    Inspect only top-level objects to avoid modifying shared Form XObjects.
    """
    groups = defaultdict(list)
    with closing(page.get_textpage()) as textpage:
        for obj in page.get_objects(filter=[raw.FPDF_PAGEOBJ_TEXT], max_depth=1, textpage=textpage):
            matrix = obj.get_matrix()
            angle = abs(math.degrees(math.atan2(matrix.b, matrix.a))) % 90
            if not 10 <= angle <= 80:
                continue
            text = " ".join(obj.extract().split())
            if len(text) < 4 or sum(c.isalpha() for c in text) < 3:
                continue
            rgba = [ctypes.c_uint() for _ in range(4)]
            if not raw.FPDFPageObj_GetFillColor(obj, *(ctypes.byref(c) for c in rgba)):
                continue
            red, green, blue, alpha = (c.value for c in rgba)
            if alpha > 128 and min(red, green, blue) < 200:
                continue
            groups[(text, round(angle))].append(obj)

    width, height = page.get_size()
    removed = 0
    for objects in groups.values():
        centers = []
        for obj in objects:
            left, bottom, right, top = obj.get_bounds()
            x, y = (left + right) / 2, (bottom + top) / 2
            if 0 <= x <= width and 0 <= y <= height:
                centers.append((x, y))
        if len(centers) < 6:
            continue
        xs, ys = zip(*centers, strict=True)
        if max(xs) - min(xs) < width * .5 or max(ys) - min(ys) < height * .5:
            continue
        for obj in objects:
            page.remove_obj(obj)
            obj.close()
            removed += 1
    if removed:
        page.gen_content()
    return removed


class LockedPdfiumPageBackend(PyPdfiumPageBackend):
    def _close_handles_locked(self):
        """Caller holds Docling's process-wide, non-reentrant PDFium lock."""
        try:
            if self.text_page is not None:
                self.text_page.close()
        finally:
            self.text_page = None
            try:
                page = getattr(self, "_ppage", None)
                if page is not None:
                    page.close()
            finally:
                self._ppage = None

    def unload(self):
        # Docling 2.80 releases pages in the assemble thread while preprocessing
        # and OCR can still use PDFium. Upstream only drops Python references,
        # allowing native finalizers to run outside the PDFium lock. Explicitly
        # close children before their page under the same lock as native reads.
        with pypdfium2_lock:
            self._close_handles_locked()


class WatermarkPdfDocumentBackend(PyPdfiumDocumentBackend):
    filter_watermarks = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.filtered_watermarks = {}

    def load_page(self, page_no):
        with pypdfium2_lock:
            backend = LockedPdfiumPageBackend(self._pdoc, self.document_hash, page_no)
            try:
                if backend.is_valid() and self.filter_watermarks:
                    count = remove_repeated_watermarks(backend._ppage)
                    if count:
                        self.filtered_watermarks[page_no + 1] = count
            except Exception:
                backend._close_handles_locked()
                raise
            return backend
