from docling_core.types.doc import BoundingBox, CoordOrigin, TableCell, TableData, TableItem

from service.tables import align_rectangular_columns


def sample():
    cells = []
    for row, texts in enumerate((["Item", "Quantity", "Cost"], ["Apples", "12", "24"])):
        for col, text in enumerate(texts):
            assigned = col if row == 0 else (col + 2) % 3
            cells.append(TableCell(text=text, row_span=1, col_span=1, start_row_offset_idx=row,
                end_row_offset_idx=row + 1, start_col_offset_idx=assigned, end_col_offset_idx=assigned + 1,
                column_header=row == 0, bbox=BoundingBox(l=col * 150, t=row * 30, r=col * 150 + 30,
                                                        b=row * 30 + 10, coord_origin=CoordOrigin.TOPLEFT)))
    return TableItem(self_ref="#/tables/0", data=TableData(table_cells=cells, num_rows=2, num_cols=3))


def test_repairs_only_indices_with_matching_rectangular_geometry():
    table = sample()
    before = [(c.text, c.bbox) for c in table.data.table_cells]
    assert align_rectangular_columns(table) == 3
    assert [cell.text for cell in table.data.grid[1]] == ["Apples", "12", "24"]
    assert before == [(c.text, c.bbox) for c in table.data.table_cells]
    assert align_rectangular_columns(table) == 0


def test_merged_cells_are_left_to_tableformer():
    table = sample()
    table.data.table_cells[-1].col_span = 2
    assert align_rectangular_columns(table) == 0


def test_ambiguous_column_alignment_is_not_rewritten():
    table = sample()
    table.data.table_cells[-1].bbox.l = 50
    table.data.table_cells[-1].bbox.r = 350
    assert align_rectangular_columns(table) == 0
