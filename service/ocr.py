"""Only actual embedded bitmap bounds may trigger OCR. No page fallback."""
from __future__ import annotations

from docling.models.stages.ocr.rapid_ocr_model import RapidOcrModel
from docling_core.types.doc import BoundingBox, CoordOrigin


def intersect(a, b):
    return max(0, min(a[2], b[2]) - max(a[0], b[0])) * max(0, min(a[3], b[3]) - max(a[1], b[1]))


def union_area(rects):
    """Avoid over-counting overlapping native text boxes in coverage decisions."""
    xs = sorted({x for r in rects for x in (r[0], r[2])})
    total = 0.0
    for left, right in zip(xs, xs[1:], strict=False):
        intervals = sorted((r[1], r[3]) for r in rects if r[0] < right and r[2] > left)
        end, height = float("-inf"), 0.0
        for top, bottom in intervals:
            height += max(0, bottom - max(top, end))
            end = max(end, bottom)
        total += (right - left) * height
    return total


class RegionOcrModel(RapidOcrModel):
    def __init__(self, *args, policy, **kwargs):
        super().__init__(*args, **kwargs)
        self.policy = policy
        self.scale = policy.ocr_dpi / 72
        self.calls = 0
        self.details = {}
        if self.enabled:
            reader = self.reader

            def count(*args, **kwargs):
                self.calls += 1
                return reader(*args, **kwargs)

            self.reader = count

    def reset(self):
        self.calls = 0
        self.details = {}

    def get_ocr_rects(self, page):
        if page._backend is None or page.size is None:
            return []
        regions, skipped = [], []
        seen = set()
        for raw in page._backend.get_bitmap_rects():
            raw = raw.to_top_left_origin(page.size.height)
            box = (max(0, raw.l), max(0, raw.t), min(page.size.width, raw.r), min(page.size.height, raw.b))
            if box in seen:
                continue
            seen.add(box)
            width, height = box[2] - box[0], box[3] - box[1]
            if width < self.policy.ocr_min_image_side or height < self.policy.ocr_min_image_side or width * height < self.policy.ocr_min_image_area:
                skipped.append({"bbox": box, "reason": "tiny_image"})
                continue
            overlaps, chars, native_seen = [], 0, set()
            for cell in page.cells:
                if cell.from_ocr or not cell.text.strip():
                    continue
                b = cell.rect.to_bounding_box().to_top_left_origin(page.size.height)
                native = (b.l, b.t, b.r, b.b)
                overlap = intersect(box, native)
                cell_area = max(0, b.r - b.l) * max(0, b.b - b.t)
                # A heading merely crossing the image boundary is not evidence
                # that the image itself already has a usable text layer.
                if cell_area <= 0 or overlap < cell_area * .8:
                    continue
                key = (native, cell.text.strip())
                if key in native_seen:
                    continue
                native_seen.add(key)
                overlaps.append((max(box[0], b.l), max(box[1], b.t), min(box[2], b.r), min(box[3], b.b)))
                chars += len(cell.text.strip()) * overlap / cell_area
            coverage = union_area(overlaps) / (width * height)
            if chars >= self.policy.ocr_min_native_chars and coverage >= self.policy.ocr_text_coverage:
                skipped.append({"bbox": box, "reason": "existing_text_layer",
                                "native_chars": int(chars), "native_coverage": coverage})
                continue
            regions.append(BoundingBox(l=box[0], t=box[1], r=box[2], b=box[3], coord_origin=CoordOrigin.TOPLEFT))
        self.details[page.page_no] = {"regions": [[b.l, b.t, b.r, b.b] for b in regions],
                                          "skipped": skipped, "cells": []}
        return regions

    def _filter_ocr_cells(self, ocr_cells, programmatic_cells):
        """Discard duplicates, not an entire OCR line for a tiny intersection."""
        retained = []
        for cell in ocr_cells:
            b = cell.rect.to_bounding_box()
            box = (b.l, b.t, b.r, b.b)
            area = max(0, b.r - b.l) * max(0, b.b - b.t)
            overlaps, texts = [], []
            for native in programmatic_cells:
                n = native.rect.to_bounding_box()
                if intersect(box, (n.l, n.t, n.r, n.b)) > 0:
                    overlaps.append((max(b.l, n.l), max(b.t, n.t), min(b.r, n.r), min(b.b, n.b)))
                    texts.append("".join(native.text.split()))
            text = "".join(cell.text.split())
            covered = area > 0 and union_area(overlaps) / area >= .8
            if not (covered and text and text in "".join(texts)):
                retained.append(cell)
        return retained

    def post_process_cells(self, ocr_cells, page):
        detail = self.details.setdefault(page.page_no, {"regions": [], "skipped": [], "cells": []})
        for cell in ocr_cells:
            b = cell.rect.to_bounding_box().to_top_left_origin(page.size.height)
            detail["cells"].append({"text": cell.text, "bbox": [b.l, b.t, b.r, b.b], "confidence": cell.confidence})
        super().post_process_cells(ocr_cells, page)
