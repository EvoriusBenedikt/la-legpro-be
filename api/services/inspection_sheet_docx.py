"""DOCX Renderer for Lembar Pemeriksaan using LP_Template.docx."""
from __future__ import annotations

import copy
import io
import os

import docx
from docx.shared import Pt

from models.inspection_sheet import InspectionSheetPayload

TEMPLATES_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "templates")
LP_TEMPLATE_PATH = os.path.join(TEMPLATES_DIR, "LP_Template.docx")
_FONT_NAME = "Trebuchet MS"
_FONT_SIZE = Pt(9.5)


def _set_cell_text(cell, text: str) -> None:
    """Replace cell text cleanly while preserving Trebuchet MS 9.5pt styling."""
    cell.text = ""
    para = cell.paragraphs[0]
    run = para.add_run(text or "")
    run.font.name = _FONT_NAME
    run.font.size = _FONT_SIZE


def render_lp_docx(payload: InspectionSheetPayload, template_path: str = LP_TEMPLATE_PATH) -> bytes:
    """Fill LP_Template.docx with InspectionSheetPayload and return DOCX bytes."""
    if not os.path.exists(template_path):
        raise FileNotFoundError(f"LP_Template.docx not found at {template_path}")

    doc = docx.Document(template_path)
    if len(doc.tables) < 3:
        raise ValueError("LP_Template.docx does not contain the expected 3 tables")

    # Table 0: Persetujuan (rows 0-4) & Mengetahui (row 5) remain blank.
    # Rows 6-11: Perihal, Para Pihak, Nomor, Tanggal, Pemohon, Keterangan.
    meta_table = doc.tables[0]
    field_values = {
        "perihal": payload.perihal,
        "para pihak": payload.para_pihak,
        "nomor": payload.nomor,
        "tanggal": payload.tanggal,
        "pemohon": payload.pemohon,
        "keterangan": payload.keterangan,
    }
    for row in meta_table.rows:
        label = (row.cells[0].text or "").strip().lower()
        if label in field_values:
            _set_cell_text(row.cells[1], field_values[label])

    # Table 1: Summary Perjanjian | Catatan Legal | Keterangan User | Paraf
    # Row 0 is header; Row 1 is the styled template row to clone.
    notes_table = doc.tables[1]
    template_row = notes_table.rows[1]
    template_tr = template_row._tr

    if not payload.rows:
        _set_cell_text(
            template_row.cells[0],
            "Tidak ditemukan klausul berisiko tinggi atau menengah pada hasil analisis.",
        )
        _set_cell_text(template_row.cells[1], "-")
        _set_cell_text(template_row.cells[2], "")
        _set_cell_text(template_row.cells[3], "")
    else:
        for idx, item in enumerate(payload.rows):
            if idx == 0:
                target_row = template_row
            else:
                new_tr = copy.deepcopy(template_tr)
                notes_table._tbl.append(new_tr)
                target_row = notes_table.rows[-1]
            _set_cell_text(target_row.cells[0], item.summary_perjanjian)
            _set_cell_text(target_row.cells[1], item.catatan_legal)
            _set_cell_text(target_row.cells[2], "")
            _set_cell_text(target_row.cells[3], "")

    # Table 2: Diperiksa & dibuat oleh (sign-off) remains blank.
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()
