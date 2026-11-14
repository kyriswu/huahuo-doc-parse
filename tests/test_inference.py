import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from service.adapter import InferenceStage


def test_lazy_model_stages_share_one_compute_budget():
    gate = threading.Lock()
    ready = threading.Barrier(3)
    observation = threading.Lock()
    active = peak = 0

    def model(label):
        nonlocal active, peak
        # Work happens when the generator is iterated, as in Docling's stages.
        with observation:
            active += 1
            peak = max(peak, active)
        try:
            threading.Event().wait(.03)
            yield label
        finally:
            with observation:
                active -= 1

    def run(label):
        stage = InferenceStage(model, gate)
        ready.wait(timeout=5)
        return list(stage(label))

    with ThreadPoolExecutor(max_workers=3) as executor:
        tasks = [executor.submit(run, name) for name in ("ocr", "layout", "table")]
        assert [task.result(timeout=5) for task in tasks] == [["ocr"], ["layout"], ["table"]]
    assert peak == 1 and active == 0


def test_failed_model_releases_compute_budget_for_other_stages():
    gate = threading.Lock()

    def failed():
        yield "partial"
        raise RuntimeError("model failed")

    with pytest.raises(RuntimeError, match="model failed"):
        list(InferenceStage(failed, gate)())
    with ThreadPoolExecutor(max_workers=1) as executor:
        next_stage = InferenceStage(lambda: iter(["recovered"]), gate)
        assert executor.submit(lambda: list(next_stage())).result(timeout=5) == ["recovered"]
