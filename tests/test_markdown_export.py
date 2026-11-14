import pytest
from docling_core.types.doc import (
    BoundingBox, ContentLayer, CoordOrigin, DocItemLabel, DoclingDocument,
    ProvenanceItem, Size, TableCell, TableData,
)

from service.adapter import export_page_markdown


def provenance(page, text=""):
    return ProvenanceItem(page_no=page, charspan=(0, len(text)),
        bbox=BoundingBox(l=20, t=20, r=500, b=80, coord_origin=CoordOrigin.TOPLEFT))


def document_with_picture_text():
    doc = DoclingDocument(name="generic-section-divider")
    for number in (1, 2):
        doc.add_page(number, Size(width=600, height=800))
        picture = doc.add_picture(prov=provenance(number))
        nested = doc.add_picture(parent=picture, prov=provenance(number))
        doc.add_heading(text=f"Section {number} 概况", level=2, parent=nested,
                        prov=provenance(number, f"Section {number} 概况"))
        doc.add_text(label=DocItemLabel.TEXT, text=f"{number}.1 Existing native paragraph",
                     parent=nested, prov=provenance(number))
        doc.add_text(label=DocItemLabel.PAGE_FOOTER, text=str(number),
                     content_layer=ContentLayer.FURNITURE, prov=provenance(number))
    return doc


@pytest.mark.parametrize("number", [1, 2])
def test_picture_children_survive_with_headings_order_and_page_filter(number):
    doc = document_with_picture_text()
    text = export_page_markdown(doc, number)
    assert f"## Section {number} 概况" in text
    assert text.count(f"Section {number} 概况") == 1
    assert text.count(f"{number}.1 Existing native paragraph") == 1
    assert text.index(f"Section {number}") < text.index("Existing native paragraph")
    assert f"Section {3-number}" not in text
    assert f"{3-number}.1 Existing native paragraph" not in text
    assert text.rstrip().endswith(str(number))
    assert "<!-- image -->" not in text and "![" not in text and "<KBIMAGE" not in text


def test_picture_caption_is_not_duplicated_when_children_are_traversed():
    doc = DoclingDocument(name="caption-and-body")
    picture = doc.add_picture()
    caption = doc.add_text(label=DocItemLabel.CAPTION, text="One caption", parent=picture)
    picture.captions.append(caption.get_ref())
    doc.add_text(label=DocItemLabel.TEXT, text="Diagram label", parent=picture)
    text = export_page_markdown(doc, 1)
    assert text.count("One caption") == 1
    assert text.count("Diagram label") == 1


def test_nested_table_keeps_existing_structure_and_document_is_not_mutated():
    doc = DoclingDocument(name="nested-table")
    picture = doc.add_picture()
    cells = [TableCell(text=text, start_row_offset_idx=row, end_row_offset_idx=row+1,
                       start_col_offset_idx=col, end_col_offset_idx=col+1,
                       row_span=1, col_span=1, column_header=row == 0)
             for row, values in enumerate((('Item', 'Amount'), ('Budget', '-11.90')))
             for col, text in enumerate(values)]
    table = doc.add_table(data=TableData(num_rows=2, num_cols=2, table_cells=cells), parent=picture)
    before = doc.model_dump()
    text = export_page_markdown(doc, 1)
    assert table.export_to_markdown(doc) in text
    assert text.count('-11.9') == 1
    assert doc.model_dump() == before


def test_ordinary_export_and_html_escaping_are_unchanged():
    doc = DoclingDocument(name="ordinary-page")
    doc.add_heading(text="Ordinary heading")
    doc.add_text(label=DocItemLabel.TEXT, text="Literal <KBIMAGE>payload</KBIMAGE> and under_score")
    expected = doc.export_to_markdown(image_placeholder="", included_content_layers=set(ContentLayer))
    actual = export_page_markdown(doc, 1)
    assert actual == expected
    assert "<KBIMAGE>" not in actual


def test_empty_picture_does_not_create_a_fake_image_asset():
    doc = DoclingDocument(name="empty-picture")
    doc.add_picture()
    assert export_page_markdown(doc, 1) == ""
