import pytest
from docling_core.types.doc import (
    BoundingBox, ContentLayer, CoordOrigin, DocItemLabel, DoclingDocument,
    ProvenanceItem, Size, TableCell, TableData,
)

from service.markdown import export_page_markdown, formula_warnings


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


def test_unresolved_formula_keeps_original_characters_in_place():
    doc = DoclingDocument(name="formula")
    doc.add_page(1, Size(width=600, height=800))
    doc.add_text(label=DocItemLabel.TEXT, text="Before equation", prov=provenance(1))
    doc.add_text(label=DocItemLabel.FORMULA, text="", orig="x² + y² < z²", prov=provenance(1))
    doc.add_text(label=DocItemLabel.TEXT, text="After equation", prov=provenance(1))
    before = doc.model_dump()

    text = export_page_markdown(doc, 1)

    assert text.index("Before equation") < text.index("x² + y² &lt; z²") < text.index("After equation")
    assert "Unresolved formula" in text
    assert "$" not in text
    assert doc.model_dump() == before


def test_formula_with_no_characters_is_visible_and_decoded_formula_is_preserved():
    doc = DoclingDocument(name="decoded-and-absent")
    doc.add_page(1, Size(width=600, height=800))
    doc.add_page(2, Size(width=600, height=800))
    doc.add_text(label=DocItemLabel.FORMULA, text=r"\frac{1}{2}", orig="1 2", prov=provenance(1))
    doc.add_text(label=DocItemLabel.FORMULA, text="", orig="", prov=provenance(2))

    assert export_page_markdown(doc, 1) == r"$$\frac{1}{2}$$"
    assert "Unresolved formula" in export_page_markdown(doc, 2)
    warnings = formula_warnings(doc, first_page=1)
    assert list(warnings) == [2]
    assert warnings[2][0]["code"] == "unresolved_formula"
    assert warnings[2][0]["bbox"] == provenance(2).bbox.model_dump(mode="json")
