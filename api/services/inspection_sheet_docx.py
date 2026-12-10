"""DOCX Renderer for Lembar Pemeriksaan using LP_Template.docx."""
from __future__ import annotations

import base64
import copy
import io
import os

import docx
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import nsdecls, qn
from docx.shared import Inches, Pt, RGBColor

from models.inspection_sheet import CatatanLegalItem, InspectionSheetPayload, InspectionSheetRow

TEMPLATES_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "templates")
LP_TEMPLATE_PATH = os.path.join(TEMPLATES_DIR, "LP_Template.docx")
_FONT_NAME = "Trebuchet MS"
_FONT_SIZE = Pt(9.5)

_RISK_COLORS: dict[str, RGBColor] = {
    "Tinggi": RGBColor(0xB9, 0x1C, 0x1C),
    "Menengah": RGBColor(0xB4, 0x53, 0x09),
    "Rendah": RGBColor(0x0F, 0x76, 0x6E),
}
_MUTED_COLOR = RGBColor(0x6B, 0x72, 0x80)


def _style_run(run, *, bold: bool = False, italic: bool = False, color: RGBColor | None = None) -> None:
    run.font.name = _FONT_NAME
    run.font.size = _FONT_SIZE
    run.bold = bold
    run.italic = italic
    if color is not None:
        run.font.color.rgb = color


def _set_cell_text(cell, text: str, *, bold: bool = False, italic: bool = False, color: RGBColor | None = None) -> None:
    """Replace cell text cleanly while preserving Trebuchet MS 9.5pt styling."""
    cell.text = ""
    para = cell.paragraphs[0]
    para.paragraph_format.space_before = Pt(1)
    para.paragraph_format.space_after = Pt(2)
    run = para.add_run(text or "")
    _style_run(run, bold=bold, italic=italic, color=color)


def _set_paraf_cell(cell, value: str, *, height_inches: float = 0.38) -> None:
    """Render either a base64 data-URI signature image or plain text into a Paraf cell."""
    raw = (value or "").strip()
    if raw.startswith("data:image/") and ";base64," in raw:
        try:
            b64_part = raw.split(";base64,", 1)[1]
            img_bytes = base64.b64decode(b64_part)
            cell.text = ""
            para = cell.paragraphs[0]
            para.alignment = docx.enum.text.WD_ALIGN_PARAGRAPH.CENTER
            para.paragraph_format.space_before = Pt(1)
            para.paragraph_format.space_after = Pt(1)
            run = para.add_run()
            run.add_picture(io.BytesIO(img_bytes), height=Inches(height_inches))
            return
        except Exception:
            pass
    _set_cell_text(cell, raw)


def _set_row_cant_split(row) -> None:
    tr_pr = row._tr.get_or_add_trPr()
    if tr_pr.find(qn("w:cantSplit")) is None:
        tr_pr.append(parse_xml(f"<w:cantSplit {nsdecls('w')}/>"))


def _set_row_tbl_header(row) -> None:
    tr_pr = row._tr.get_or_add_trPr()
    if tr_pr.find(qn("w:tblHeader")) is None:
        tr_pr.append(parse_xml(f"<w:tblHeader {nsdecls('w')}/>"))


def _append_note_runs(para, note: CatatanLegalItem) -> None:
    """Append styled runs for a single CatatanLegalItem onto an existing paragraph."""
    ref = (note.referensi or "Klausul Tidak Ditemukan").strip()
    _style_run(para.add_run(f"[{ref}] "), bold=True)

    risk_color = _RISK_COLORS.get(note.risk_level, _RISK_COLORS["Menengah"])
    _style_run(para.add_run(f"[Risiko {note.risk_level}] "), bold=True, color=risk_color)

    gap = (note.celah_atau_risiko or "").strip()
    rec = (note.rekomendasi_konkret or "").strip()
    dasar = (getattr(note, "dasar_hukum", "") or "").strip()

    if gap:
        _style_run(para.add_run(f"{gap} "))

    if dasar and dasar.lower() not in gap.lower() and dasar.lower() not in rec.lower():
        _style_run(para.add_run("Dasar Regulasi: "), bold=True)
        _style_run(para.add_run(f"{dasar}. "))

    if rec:
        _style_run(para.add_run("Rekomendasi: "), bold=True)
        _style_run(para.add_run(rec))


def _render_pasal_cell(cell, item: InspectionSheetRow, idx: int) -> None:
    """Render a single Pasal cell in the 5-column table."""
    cell.text = ""
    para = cell.paragraphs[0]
    para.paragraph_format.space_before = Pt(1)
    para.paragraph_format.space_after = Pt(2)

    raw = (item.summary_perjanjian or "").strip()
    prefix = f"{idx}."
    if raw.startswith(prefix):
        raw = raw[len(prefix):].strip()

    if item.is_missing_clauses_row:
        _style_run(para.add_run(raw), bold=True)
    elif ": " in raw:
        lead, rest = raw.split(": ", 1)
        _style_run(para.add_run(f"{lead}: "), bold=True)
        _style_run(para.add_run(rest))
    else:
        _style_run(para.add_run(raw))


def _render_catatan_cell(cell, item: InspectionSheetRow) -> None:
    """Render Catatan Legal for a single row (1 note, multiple lettered notes, or fallback)."""
    cell.text = ""
    if item.notes and len(item.notes) == 1:
        p = cell.paragraphs[0]
        p.paragraph_format.space_before = Pt(1)
        p.paragraph_format.space_after = Pt(2)
        _append_note_runs(p, item.notes[0])
    elif item.notes and len(item.notes) > 1:
        for sub_idx, note in enumerate(item.notes):
            letter = chr(ord("a") + (sub_idx % 26))
            p_sub = cell.paragraphs[0] if sub_idx == 0 else cell.add_paragraph()
            p_sub.paragraph_format.left_indent = Inches(0.20)
            p_sub.paragraph_format.first_line_indent = Inches(-0.20)
            p_sub.paragraph_format.space_before = Pt(1)
            p_sub.paragraph_format.space_after = Pt(3)
            _style_run(p_sub.add_run(f"{letter}. "), bold=True)
            _append_note_runs(p_sub, note)
    else:
        fallback_text = (item.catatan_legal or "").strip() or "Tidak ada catatan khusus."
        is_muted = fallback_text.lower() == "tidak ada catatan khusus."
        p = cell.paragraphs[0]
        p.paragraph_format.space_before = Pt(1)
        p.paragraph_format.space_after = Pt(2)
        _style_run(p.add_run(fallback_text), italic=is_muted, color=_MUTED_COLOR if is_muted else None)


def _render_keterangan_cell(cell, keterangan: str) -> None:
    """Render Keterangan lines as clean bulleted paragraphs."""
    cell.text = ""
    lines = [ln.strip() for ln in (keterangan or "").splitlines() if ln.strip()]
    if not lines:
        _set_cell_text(cell, "-")
        return
    for idx, ln in enumerate(lines):
        para = cell.paragraphs[0] if idx == 0 else cell.add_paragraph()
        para.paragraph_format.space_before = Pt(1)
        para.paragraph_format.space_after = Pt(3)
        if ln.startswith("- "):
            para.paragraph_format.left_indent = Inches(0.18)
            para.paragraph_format.first_line_indent = Inches(-0.18)
            _style_run(para.add_run(f"•  {ln[2:].strip()}"))
        else:
            _style_run(para.add_run(ln))


def render_lp_docx(payload: InspectionSheetPayload, template_path: str = LP_TEMPLATE_PATH) -> bytes:
    """Fill LP_Template.docx with InspectionSheetPayload and return DOCX bytes."""
    if not os.path.exists(template_path):
        raise FileNotFoundError(f"LP_Template.docx not found at {template_path}")

    doc = docx.Document(template_path)
    if len(doc.tables) < 3:
        raise ValueError("LP_Template.docx does not contain the expected 3 tables")

    # Table 0: Persetujuan (rows 1-4), Mengetahui (row 5), and metadata (rows 6-11).
    meta_table = doc.tables[0]
    persetujuan_entries = list(payload.persetujuan or [])
    for idx in range(4):
        target_row = meta_table.rows[1 + idx]
        entry = persetujuan_entries[idx] if idx < len(persetujuan_entries) else None
        _set_cell_text(target_row.cells[1], entry.kepada if entry else "")
        _set_cell_text(target_row.cells[2], entry.tanggal if entry else "")
        _set_paraf_cell(target_row.cells[3], entry.paraf if entry else "", height_inches=0.28)
    if len(persetujuan_entries) > 4:
        anchor_tr = meta_table.rows[5]._tr
        proto_tr = copy.deepcopy(meta_table.rows[4]._tr)
        for extra_idx, entry in enumerate(persetujuan_entries[4:]):
            new_tr = copy.deepcopy(proto_tr)
            anchor_tr.addprevious(new_tr)
            extra_row = meta_table.rows[5 + extra_idx]
            _set_cell_text(extra_row.cells[1], entry.kepada)
            _set_cell_text(extra_row.cells[2], entry.tanggal)
            _set_paraf_cell(extra_row.cells[3], entry.paraf, height_inches=0.28)
        # Expand vertical merge on 'Persetujuan' cell across all persetujuan rows
        for r_i in range(1, 1 + len(persetujuan_entries)):
            meta_table.rows[0].cells[0].merge(meta_table.rows[r_i].cells[0])

    mengetahui_row = meta_table.rows[1 + max(4, len(persetujuan_entries))]
    _set_cell_text(mengetahui_row.cells[1], payload.mengetahui.kepada)
    _set_cell_text(mengetahui_row.cells[2], payload.mengetahui.tanggal)
    _set_paraf_cell(mengetahui_row.cells[3], payload.mengetahui.paraf, height_inches=0.28)

    field_values = {
        "dokumen": payload.perihal,
        "perihal": payload.perihal,
        "mitra": payload.para_pihak,
        "para pihak": payload.para_pihak,
        "nomor": payload.nomor,
        "tanggal": payload.tanggal,
        "pemohon": payload.pemohon,
        "keterangan": payload.keterangan,
    }
    for row in meta_table.rows:
        label = (row.cells[0].text or "").strip().lower()
        if label == "keterangan":
            _render_keterangan_cell(row.cells[1], payload.keterangan)
        elif label in {"mitra", "para pihak"}:
            _set_cell_text(row.cells[1], field_values[label], bold=True)
        elif label in field_values:
            _set_cell_text(row.cells[1], field_values[label])

    # Table 1: No. | Pasal | Catatan Legal | Keterangan User | Paraf User
    # Row 0 is header (repeat across pages); Row 1 is template data row; last row is Catatan Tambahan.
    notes_table = doc.tables[1]
    _set_row_tbl_header(notes_table.rows[0])

    template_row = notes_table.rows[1]
    template_tr_proto = copy.deepcopy(template_row._tr)
    has_extra_notes_row = len(notes_table.rows) >= 3
    extra_tr = notes_table.rows[-1]._tr if has_extra_notes_row else None
    if has_extra_notes_row:
        extra_row = notes_table.rows[-1]
        _set_row_cant_split(extra_row)
        extra_cell = extra_row.cells[0]
        extra_cell.text = ""
        p_lbl = extra_cell.paragraphs[0]
        _style_run(p_lbl.add_run("Catatan Tambahan (Jika ada):"), bold=False)
        extra_txt = (payload.catatan_tambahan or "").strip()
        if extra_txt:
            for ln in extra_txt.splitlines():
                p_ln = extra_cell.add_paragraph()
                _style_run(p_ln.add_run(ln))
        else:
            for _ in range(3):
                extra_cell.add_paragraph("")

    if not payload.rows:
        _set_row_cant_split(template_row)
        _set_cell_text(template_row.cells[0], "-")
        _set_cell_text(
            template_row.cells[1],
            "Tidak ditemukan klausul berisiko tinggi atau menengah pada hasil analisis.",
        )
        _set_cell_text(template_row.cells[2], payload.konfirmasi_user or "-", italic=bool(payload.konfirmasi_user))
        _set_cell_text(template_row.cells[3], "")
        _set_cell_text(template_row.cells[4], "")
    else:
        for idx, item in enumerate(payload.rows, start=1):
            if idx == 1:
                target_row = template_row
            else:
                new_tr = copy.deepcopy(template_tr_proto)
                if extra_tr is not None:
                    extra_tr.addprevious(new_tr)
                else:
                    notes_table._tbl.append(new_tr)
                target_row = notes_table.rows[idx]

            _set_row_cant_split(target_row)
            _set_cell_text(target_row.cells[0], f"{idx}.")
            _render_pasal_cell(target_row.cells[1], item, idx)
            _render_catatan_cell(target_row.cells[2], item)
            _set_cell_text(target_row.cells[3], (item.keterangan_user or "").strip())
            _set_paraf_cell(target_row.cells[4], (item.paraf_user or "").strip(), height_inches=0.34)

    # Table 2: Diperiksa & dibuat oleh (sign-off) — prevent page-break splitting.
    signoff_table = doc.tables[2]
    if len(signoff_table.rows) >= 3:
        box_row = signoff_table.rows[2]
        _set_cell_text(box_row.cells[1], payload.signoff.manager.tanggal)
        _set_paraf_cell(box_row.cells[2], payload.signoff.manager.paraf, height_inches=0.45)
        _set_cell_text(box_row.cells[3], payload.signoff.pembuat.tanggal)
        _set_paraf_cell(box_row.cells[4], payload.signoff.pembuat.paraf, height_inches=0.45)
    for r_idx, s_row in enumerate(signoff_table.rows):
        _set_row_cant_split(s_row)
        if r_idx < len(signoff_table.rows) - 1:
            for cell in s_row.cells:
                for p in cell.paragraphs:
                    p.paragraph_format.keep_with_next = True

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()
