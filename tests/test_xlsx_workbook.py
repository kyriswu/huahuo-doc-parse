from types import SimpleNamespace

from docling.datamodel.base_models import InputFormat
from docling.document_converter import DocumentConverter
from openpyxl import Workbook

from service.adapter import Adapter
from service.config import ParseOptions, Settings


def test_all_worksheets_are_extracted_in_one_logical_page(tmp_path, monkeypatch):
    path = tmp_path / "approval.xlsx"
    workbook = Workbook()
    workbook.active.title = "Overview"
    workbook.active.append(["Project", "Amount"])
    workbook.active.append(["Copper", 173])
    approval = workbook.create_sheet("Approval")
    approval.append(["Code", "Amount"])
    approval.append(["Silver-92841", 286])
    workbook.save(path)

    adapter = Adapter.__new__(Adapter)
    adapter.converter = DocumentConverter(allowed_formats=[InputFormat.XLSX])
    adapter.settings = Settings()
    adapter.pipeline = SimpleNamespace(ocr_model=SimpleNamespace(details={}, calls=0))
    adapter.picture_regions = 0
    adapter.quantized = []
    monkeypatch.setattr(adapter, "configure", lambda options: None)

    output = adapter.parse({"path": str(path), "directory": str(tmp_path / "output"),
                            "start": 1, "end": 1, "options": ParseOptions().model_dump()})

    assert len(output["pages"]) == 1
    page = output["pages"][0]
    assert page["page_number"] == 1
    assert "Copper" in page["content"]
    assert "Silver-92841" in page["content"]
    assert len(page["tables"]) == 2
    assert page["tables"][1]["cells"][1] == ["Silver-92841", "286"]
