import asyncio
import hashlib
from types import SimpleNamespace

import pytest
from docling_core.types.doc import BoundingBox, CoordOrigin
from docling_core.types.doc.page import BoundingRectangle, TextCell

from service.config import Settings
from service.jobs import JobManager
from service.ocr import RegionOcrModel
from service.oss_resources import resource_uuid
from service.storage import LocalStore, Publisher

SOURCE = "11111111-1111-4111-8111-111111111111"
RUN = "22222222-2222-4222-8222-222222222222"

@pytest.mark.asyncio
async def test_publishing_keeps_page_and_receipt_order_with_distinct_inflight_images():
    first, second = asyncio.Event(), asyncio.Event()
    seen = []

    class Store:
        async def publish(self, asset, context, name):
            digest = asset["sha256"]
            seen.append(digest)
            if asset["token"] == "@a":
                await second.wait()
                first.set()
            if digest == "b":
                second.set()
                assert not first.is_set()
            if asset["token"] == "@c":
                assert first.is_set()
            return asset, {"sha256": digest}, f'<{asset["token"][1:]}>'

    pages = [
        {"content": "@a @b", "assets": [{"token": "@a", "sha256": "a"}, {"token": "@b", "sha256": "b"}]},
        {"content": "@c", "assets": [{"token": "@c", "sha256": "a"}]},
    ]
    manager = JobManager(Settings(upload_concurrency=2), None, Store())
    images, receipts = await asyncio.wait_for(manager._publish_pages(pages, {}, "fixture.pdf"), 1)
    assert seen == ["a", "b", "a"]
    assert [asset["token"] for asset in images] == ["@a", "@b", "@c"]
    assert [receipt["sha256"] for receipt in receipts] == ["a", "b", "a"]
    assert pages == [{"content": "<a> <b>", "image_indices": [0, 1]},
                     {"content": "<c>", "image_indices": [2]}]


def test_uuid_mapping_matches_xberg_rust_fixed_vector():
    assert resource_uuid(SOURCE, RUN, "image/jpeg", "0" * 64) == "f859241e-6425-577b-9c7d-907088e571ba"


def policy():
    return Settings(workers=1, threads=1)


def model():
    obj = RegionOcrModel.__new__(RegionOcrModel)
    obj.policy, obj.details = policy(), {}
    return obj


def text_cell(text, box, from_ocr=False):
    return TextCell(index=0, text=text, orig=text, from_ocr=from_ocr,
                    rect=BoundingRectangle.from_bounding_box(
                        BoundingBox(l=box[0], t=box[1], r=box[2], b=box[3], coord_origin=CoordOrigin.TOPLEFT)))


def page(rects, cells=None):
    return SimpleNamespace(page_no=1, size=SimpleNamespace(width=600, height=800), cells=cells or [],
        _backend=SimpleNamespace(get_bitmap_rects=lambda: [BoundingBox(l=a, t=b, r=c, b=d, coord_origin=CoordOrigin.TOPLEFT)
                                                         for a, b, c, d in rects]))


def test_native_pages_never_trigger_ocr_even_with_zero_text():
    obj = model()
    assert obj.get_ocr_rects(page([])) == []


def test_high_coverage_does_not_expand_to_full_page():
    obj = model()
    rects = obj.get_ocr_rects(page([(10, 10, 590, 790)]))
    assert [(r.l, r.t, r.r, r.b) for r in rects] == [(10, 10, 590, 790)]


def test_real_full_page_scan_is_still_eligible():
    assert len(model().get_ocr_rects(page([(0, 0, 600, 800)]))) == 1


def test_tiny_images_and_duplicate_rectangles_are_skipped():
    obj = model()
    assert len(obj.get_ocr_rects(page([(1, 1, 5, 5), (10, 10, 300, 300), (10, 10, 300, 300)]))) == 1
    assert obj.details[1]["skipped"][0]["reason"] == "tiny_image"


def test_existing_substantial_text_layer_avoids_redundant_ocr():
    box = BoundingBox(l=0, t=0, r=600, b=800, coord_origin=CoordOrigin.TOPLEFT)
    cell = SimpleNamespace(from_ocr=False, text="native" * 100, rect=SimpleNamespace(to_bounding_box=lambda: box))
    obj = model()
    assert obj.get_ocr_rects(page([(0, 0, 600, 800)], [cell])) == []
    assert obj.details[1]["skipped"][0]["reason"] == "existing_text_layer"


def test_native_text_crossing_an_image_does_not_establish_its_text_layer():
    cell = text_cell("A heading outside the image. " * 10, (0, 0, 600, 800))
    obj = model()
    assert len(obj.get_ocr_rects(page([(100, 100, 500, 700)], [cell]))) == 1


def test_duplicated_native_cells_do_not_inflate_character_evidence():
    cell = text_cell("short native label " * 2, (0, 0, 600, 800))
    assert len(model().get_ocr_rects(page([(0, 0, 600, 800)], [cell] * 10))) == 1


def test_a_small_native_overlap_does_not_discard_an_ocr_line():
    native = text_cell("1", (0, 0, 5, 5))
    recognized = text_cell("Certificate valid until 2028", (0, 0, 400, 20), True)
    assert model()._filter_ocr_cells([recognized], [native]) == [recognized]


def test_duplicate_ocr_of_a_covered_native_line_is_still_filtered():
    native = text_cell("The same native sentence", (0, 0, 400, 20))
    recognized = text_cell("The same native sentence", (0, 0, 400, 20), True)
    assert model()._filter_ocr_cells([recognized], [native]) == []


async def test_failed_upload_never_returns_publishable_kbimage(tmp_path):
    class FailingStore:
        def upload(self, *_):
            raise RuntimeError("storage unavailable")
    path = tmp_path / "asset.jpg"
    path.write_bytes(b"jpeg")
    asset = {"path": str(path), "sha256": hashlib.sha256(b"jpeg").hexdigest(), "mime_type": "image/jpeg",
             "page_number": 1, "format": "jpeg", "image_index": 0, "ocr_text": "correct OCR", "ocr_status": "ok"}
    publisher = Publisher(policy(), store=FailingStore())
    with pytest.raises(RuntimeError):
        await publisher.publish(asset, {"source_resource_id": SOURCE, "parse_run_id": RUN}, "input.pdf")


def test_local_resource_reuse_verifies_content_and_preserves_ledger(tmp_path):
    store = LocalStore(tmp_path)
    data = b"stored jpeg"
    digest = hashlib.sha256(data).hexdigest()
    metadata = {"source_resource_id": SOURCE, "parse_run_id": RUN, "mime_type": "image/jpeg", "sha256": digest,
                "resource_id": resource_uuid(SOURCE, RUN, "image/jpeg", digest)}
    store.upload(metadata, data)
    assert store.upload(metadata, data)["reused"]
    assert len(LocalStore(tmp_path).manifest(RUN)["uploaded_resources"]) == 1
    (tmp_path / metadata["resource_id"]).write_bytes(b"corrupt")
    with pytest.raises(ValueError):
        store.upload(metadata, data)
