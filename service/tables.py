"""Guard a known fast-TableFormer column permutation using unambiguous geometry."""
from __future__ import annotations


def export_table(table, page_number, index):
    """Keep the legacy grid and expose actual model-predicted merged spans."""
    cells = [[cell.text for cell in row] for row in table.data.grid]
    span_fields = {"text", "row_span", "col_span", "start_row_offset_idx", "end_row_offset_idx",
                   "start_col_offset_idx", "end_col_offset_idx", "bbox"}
    return {"table_id": f"table-{page_number}-{index + 1}", "page_number": page_number,
            "cells": cells, "columns": cells[0] if cells else [],
            "num_rows": table.data.num_rows, "num_cols": table.data.num_cols,
            "merged_cells": [cell.model_dump(mode="json", include=span_fields)
                             for cell in table.data.table_cells if cell.row_span > 1 or cell.col_span > 1],
            "bounding_box": table.prov[0].bbox.model_dump(mode="json") if table.prov else None}


def empty_table_warning(table):
    if not any(text.strip() for row in table["cells"] for text in row):
        return {"code": "empty_table", "page_number": table["page_number"], "table_id": table["table_id"],
                "message": "A table region was returned without recognized cell text; verify the source page."}
    return None


def align_rectangular_columns(table):
    """Repair only complete, unmerged grids with a clearly aligned header row.

    Fast TableFormer can append row-header cells to the final column even when
    their bounding boxes are at the far left. Do not infer new cells, spans, text
    or rows; change indices only when every body cell agrees with header geometry.
    """
    data = table.data
    if data.num_cols < 2 or data.num_rows < 2 or len(data.table_cells) != data.num_cols * data.num_rows:
        return 0
    rows = [[] for _ in range(data.num_rows)]
    for cell in data.table_cells:
        if cell.bbox is None or cell.row_span != 1 or cell.col_span != 1 or not 0 <= cell.start_row_offset_idx < len(rows):
            return 0
        if cell.bbox.coord_origin.value != "TOPLEFT":
            return 0
        rows[cell.start_row_offset_idx].append(cell)
    if any(len(row) != data.num_cols for row in rows):
        return 0
    header = sorted(rows[0], key=lambda c: c.bbox.l)
    if not all(c.column_header and c.start_col_offset_idx == i for i, c in enumerate(header)):
        return 0
    centers = [(c.bbox.l + c.bbox.r) / 2 for c in header]
    gap = min(b - a for a, b in zip(centers, centers[1:], strict=False))
    if gap <= 0:
        return 0
    ordered = [sorted(row, key=lambda c: c.bbox.l) for row in rows]
    for row in ordered:
        for first, second in zip(row, row[1:], strict=False):
            if first.bbox.r >= second.bbox.l:
                return 0
        for index, cell in enumerate(row):
            if abs((cell.bbox.l + cell.bbox.r) / 2 - centers[index]) > gap * .3:
                return 0
    repairs = 0
    for row in ordered[1:]:
        for index, cell in enumerate(row):
            if cell.start_col_offset_idx != index:
                cell.start_col_offset_idx, cell.end_col_offset_idx = index, index + 1
                repairs += 1
    return repairs
