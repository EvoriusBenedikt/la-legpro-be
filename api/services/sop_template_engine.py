"""DOCX template inspection, deterministic SOP section extraction, and
style-preserving DOCX export engine for Category 2 (Cases 8-12).

All generated DOCX exports enforce a mandatory non-finalized draft header
and approval notice box ("DRAFT — MEMERLUKAN PERSETUJUAN").
"""
from __future__ import annotations

import io
import os
import re
from typing import Any, Optional

import docx
from docx.enum.section import WD_ORIENT
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor
from lxml import html as lhtml
from markdown_it import MarkdownIt

from services import html_docx

DRAFT_HEADER_TEXT = "DRAFT — MEMERLUKAN PERSETUJUAN / BELUM DISAHKAN"
DRAFT_BANNER_HTML = (
    '<div class="sop-draft-banner" '
    'style="background:#FEF2F2;border:1.5px solid #DC2626;color:#991B1B;'
    'padding:10px 14px;border-radius:6px;margin-bottom:14px;font-weight:700;">'
    "STATUS: DRAFT — MEMERLUKAN PERSETUJUAN (BELUM DISAHKAN)"
    "</div>"
)

_PLACEHOLDER_RE = re.compile(r"(\[[^\]\n]{2,60}\]|\{\{[^}\n]{2,60}\}\}|<[^>\n]{2,60}>)")
_BAB_RE = re.compile(r"^(BAB\s+[IVXLC\d]+(?:\s*[:\-–—]?\s*.*)?)$", re.IGNORECASE)
_PASAL_RE = re.compile(r"^(Pasal\s+\d+(?:\s*[:\-–—]?\s*.*)?)$", re.IGNORECASE)
_MD_HEADING_RE = re.compile(r"^(#{1,4})\s+(.+)$")
_NUM_HEADING_RE = re.compile(r"^(\d+(?:\.\d+){0,3})\.?\s+([A-ZÀ-ÖØ-Ý0-9][^\n]{1,120})$")

_md_parser = MarkdownIt("commonmark").enable("table")


def _detect_numbering_pattern(text: str, style_name: str) -> str:
    t = (text or "").strip()
    if _BAB_RE.match(t):
        return "BAB"
    if _PASAL_RE.match(t):
        return "Pasal"
    m = re.match(r"^(\d+(?:\.\d+)+)\b", t)
    if m:
        return m.group(1)
    m2 = re.match(r"^(\d+)\.", t)
    if m2:
        return f"{m2.group(1)}."
    if "heading" in (style_name or "").lower():
        return style_name
    return "plain"


def _is_heading_paragraph(text: str, style_name: str) -> tuple[bool, int]:
    t = (text or "").strip()
    if not t:
        return False, 0
    sname = (style_name or "").lower()
    if sname.startswith("heading"):
        m = re.search(r"(\d+)", sname)
        return True, int(m.group(1)) if m else 1
    if _BAB_RE.match(t):
        return True, 1
    if _PASAL_RE.match(t):
        return True, 2
    if re.match(r"^\d+\.\d+\.\d+\.?\s+\S+", t):
        return True, 3
    if re.match(r"^\d+\.\d+\.?\s+\S+", t):
        return True, 2
    if re.match(r"^\d+\.\s+[A-ZÀ-ÖØ-Ý][^\n]{1,100}$", t):
        return True, 1
    return False, 0


def inspect_docx_template(file_path: str) -> dict[str, Any]:
    """Inspect a .docx Bank template and extract headings, tables, placeholders, and styles."""
    if not file_path or not os.path.exists(file_path):
        raise FileNotFoundError(f"Template file not found: {file_path}")

    doc = docx.Document(file_path)
    headings: list[dict[str, Any]] = []
    placeholders_seen: list[str] = []

    def _collect_placeholders(txt: str) -> None:
        for match in _PLACEHOLDER_RE.findall(txt or ""):
            if match not in placeholders_seen:
                placeholders_seen.append(match)

    for p in doc.paragraphs:
        txt = (p.text or "").strip()
        if not txt:
            continue
        _collect_placeholders(txt)
        style_name = p.style.name if p.style else "Normal"
        is_h, level = _is_heading_paragraph(txt, style_name)
        if is_h:
            headings.append(
                {
                    "level": level,
                    "style": style_name,
                    "text": txt,
                    "numbering_pattern": _detect_numbering_pattern(txt, style_name),
                }
            )

    tables: list[dict[str, Any]] = []
    for idx, tbl in enumerate(doc.tables):
        row_count = len(tbl.rows)
        col_count = len(tbl.columns) if tbl.rows else 0
        headers: list[str] = []
        all_cells_text: list[str] = []
        if tbl.rows:
            headers = [(c.text or "").strip() for c in tbl.rows[0].cells]
        for row in tbl.rows:
            for cell in row.cells:
                ctext = (cell.text or "").strip()
                _collect_placeholders(ctext)
                if ctext:
                    all_cells_text.append(ctext.lower())

        joined = " ".join(all_cells_text)
        is_meta = any(
            kw in joined
            for kw in (
                "nomor dokumen",
                "no. dokumen",
                "nama sop",
                "tanggal berlaku",
                "disusun oleh",
                "disetujui oleh",
                "revisi",
                "halaman",
            )
        )
        tables.append(
            {
                "index": idx,
                "headers": headers,
                "row_count": row_count,
                "col_count": col_count,
                "is_metadata_table": is_meta,
            }
        )

    # Extract style & page setup metadata
    font_name = None
    font_size_pt = None
    try:
        normal = doc.styles["Normal"]
        font_name = normal.font.name
        if normal.font.size is not None:
            font_size_pt = round(normal.font.size.pt, 1)
    except Exception:
        pass

    sec = doc.sections[0] if doc.sections else None
    styles = {
        "font_name": font_name or "Arial",
        "font_size_pt": font_size_pt or 10.5,
        "page_width_cm": round(sec.page_width.cm, 2) if sec and sec.page_width else 21.0,
        "page_height_cm": round(sec.page_height.cm, 2) if sec and sec.page_height else 29.7,
        "top_margin_cm": round(sec.top_margin.cm, 2) if sec and sec.top_margin else 2.2,
        "bottom_margin_cm": round(sec.bottom_margin.cm, 2) if sec and sec.bottom_margin else 2.2,
        "left_margin_cm": round(sec.left_margin.cm, 2) if sec and sec.left_margin else 2.2,
        "right_margin_cm": round(sec.right_margin.cm, 2) if sec and sec.right_margin else 2.2,
    }

    outline_lines = [f"Font: {styles['font_name']} ({styles['font_size_pt']}pt)"]
    if headings:
        outline_lines.append("Struktur Bab/Subbab:")
        for h in headings[:40]:
            indent = "  " * max(0, h["level"] - 1)
            outline_lines.append(f"{indent}- [{h['numbering_pattern']}] {h['text']}")
    if tables:
        outline_lines.append("Tabel Template:")
        for t in tables[:10]:
            kind = "Metadata/Pengesahan" if t["is_metadata_table"] else "Tabel Isi"
            outline_lines.append(
                f"- Tabel #{t['index'] + 1} ({kind}, {t['row_count']}x{t['col_count']}): "
                + " | ".join(h for h in t["headers"] if h)[:120]
            )
    if placeholders_seen:
        outline_lines.append("Placeholder: " + ", ".join(placeholders_seen[:30]))

    return {
        "headings": headings,
        "tables": tables,
        "placeholders": placeholders_seen,
        "styles": styles,
        "outline_text": "\n".join(outline_lines),
    }


def _read_docx_plain_lines(file_path: str) -> list[str]:
    doc = docx.Document(file_path)
    lines: list[str] = []
    for p in doc.paragraphs:
        txt = (p.text or "").rstrip()
        if txt:
            lines.append(txt)
    for tbl in doc.tables:
        for row in tbl.rows:
            cells = [(c.text or "").strip() for c in row.cells if (c.text or "").strip()]
            if cells:
                lines.append(" | ".join(cells))
    return lines


def _is_section_boundary(line: str) -> Optional[str]:
    s = line.strip()
    if not s:
        return None
    if _BAB_RE.match(s):
        return s
    if _PASAL_RE.match(s):
        return s
    m_md = _MD_HEADING_RE.match(s)
    if m_md:
        return m_md.group(2).strip()
    m_num = _NUM_HEADING_RE.match(s)
    if m_num:
        # Avoid false positives on numbered list items inside paragraphs that end with period sentences > 100 chars
        return s
    return None


def extract_docx_sections(file_path_or_text: str, is_file: bool = False) -> list[dict[str, str]]:
    """Deterministically split an SOP (DOCX file or raw/Markdown text) into ordered sections.

    Each section has: section_id ('S1', 'S2', ...), heading, body, raw.
    Untouched sections can be re-emitted verbatim using `raw`.
    """
    if is_file:
        if not os.path.exists(file_path_or_text):
            raise FileNotFoundError(f"SOP file not found: {file_path_or_text}")
        if file_path_or_text.lower().endswith(".docx"):
            lines = _read_docx_plain_lines(file_path_or_text)
        else:
            with open(file_path_or_text, "r", encoding="utf-8", errors="replace") as f:
                lines = f.read().splitlines()
    else:
        lines = (file_path_or_text or "").splitlines()

    sections: list[dict[str, str]] = []
    cur_heading: Optional[str] = None
    cur_raw_lines: list[str] = []
    cur_body_lines: list[str] = []

    def _flush() -> None:
        nonlocal cur_heading, cur_raw_lines, cur_body_lines
        if cur_heading is None and not any(l.strip() for l in cur_raw_lines):
            return
        idx = len(sections) + 1
        heading = cur_heading or "Pendahuluan"
        raw = "\n".join(cur_raw_lines).strip("\n")
        body = "\n".join(cur_body_lines).strip("\n")
        sections.append(
            {
                "section_id": f"S{idx}",
                "heading": heading,
                "body": body,
                "raw": raw,
            }
        )
        cur_heading = None
        cur_raw_lines = []
        cur_body_lines = []

    for line in lines:
        boundary = _is_section_boundary(line)
        if boundary is not None:
            _flush()
            cur_heading = boundary
            cur_raw_lines = [line]
            cur_body_lines = []
        else:
            cur_raw_lines.append(line)
            cur_body_lines.append(line)

    _flush()
    if not sections and (file_path_or_text or "").strip():
        raw_text = (file_path_or_text or "").strip()
        sections.append(
            {
                "section_id": "S1",
                "heading": "Dokumen SOP",
                "body": raw_text,
                "raw": raw_text,
            }
        )
    return sections


def markdown_to_sop_html(markdown_text: str, draft_banner: bool = True) -> str:
    """Convert SOP Markdown (including GFM tables) to clean HTML, optionally prepending Draft banner."""
    body_html = _md_parser.render(markdown_text or "")
    if draft_banner:
        return f"{DRAFT_BANNER_HTML}\n{body_html}"
    return body_html


def _set_cell_shading(cell, fill_hex: str) -> None:
    tcPr = cell._tc.get_or_add_tcPr()
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), fill_hex)
    tcPr.append(shd)


def _apply_draft_running_header(doc: docx.Document) -> None:
    """Add mandatory DRAFT running header to every section of the DOCX."""
    for sec in doc.sections:
        header = sec.header
        header.is_linked_to_previous = False
        # Avoid duplicate header if already present
        existing = "\n".join(p.text for p in header.paragraphs)
        if DRAFT_HEADER_TEXT in existing:
            continue
        p = header.paragraphs[0] if header.paragraphs else header.add_paragraph()
        p.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        run = p.add_run(DRAFT_HEADER_TEXT)
        run.bold = True
        run.font.size = Pt(8.5)
        run.font.color.rgb = RGBColor(0x99, 0x1B, 0x1B)


def _prepend_draft_notice_box(doc: docx.Document, title: str, metadata: Optional[dict] = None) -> None:
    """Insert a visible document control / draft notice box at the top of the document."""
    meta = metadata or {}
    tbl = doc.add_table(rows=1, cols=1)
    tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    cell = tbl.cell(0, 0)
    _set_cell_shading(cell, "FEF2F2")
    p = cell.paragraphs[0]
    r1 = p.add_run("STATUS DOKUMEN: DRAFT — MEMERLUKAN PERSETUJUAN (BELUM DISAHKAN)\n")
    r1.bold = True
    r1.font.size = Pt(10)
    r1.font.color.rgb = RGBColor(0x99, 0x1B, 0x1B)
    r2 = p.add_run(
        f"Judul: {title} | Nomor: {meta.get('document_number', '[NOMOR_DOKUMEN]')} | "
        "Dokumen ini merupakan draf yang disusun dengan bantuan AI dan wajib direview serta disahkan pejabat berwenang."
    )
    r2.font.size = Pt(8.5)
    r2.font.color.rgb = RGBColor(0x7F, 0x1D, 0x1D)

    # Move the notice table before the first body element if body already has content
    body = doc._body._body
    tbl_el = tbl._tbl
    if len(body) > 1:
        body.remove(tbl_el)
        body.insert(0, tbl_el)


def _replace_placeholders_in_doc(doc: docx.Document, title: str, metadata: Optional[dict]) -> None:
    """Replace bracket/brace placeholders inside template tables and paragraphs."""
    meta = dict(metadata or {})
    replacements: dict[str, str] = {
        "[NAMA_SOP]": title,
        "{{NAMA_SOP}}": title,
        "[JUDUL_SOP]": title,
        "{{JUDUL_SOP}}": title,
        "[JUDUL]": title,
        "{{JUDUL}}": title,
        "[STATUS]": "DRAFT — MEMERLUKAN PERSETUJUAN",
        "{{STATUS}}": "DRAFT — MEMERLUKAN PERSETUJUAN",
        "[NOMOR_DOKUMEN]": str(meta.get("document_number") or "[NOMOR_DOKUMEN — DIISI INTERNAL]"),
        "{{NOMOR_DOKUMEN}}": str(meta.get("document_number") or "[NOMOR_DOKUMEN — DIISI INTERNAL]"),
        "[TANGGAL_BERLAKU]": str(meta.get("effective_date") or "[TANGGAL_BERLAKU — DIISI INTERNAL]"),
        "{{TANGGAL_BERLAKU}}": str(meta.get("effective_date") or "[TANGGAL_BERLAKU — DIISI INTERNAL]"),
        "[UNIT_KERJA]": str(meta.get("unit") or "[UNIT_KERJA — DIISI INTERNAL]"),
        "{{UNIT_KERJA}}": str(meta.get("unit") or "[UNIT_KERJA — DIISI INTERNAL]"),
    }
    for k, v in meta.items():
        if isinstance(v, (str, int, float)):
            replacements[f"[{k.upper()}]"] = str(v)
            replacements[f"{{{{{k.upper()}}}}}"] = str(v)

    def _replace_in_paragraph(p) -> None:
        full_text = p.text or ""
        updated = full_text
        for key, val in replacements.items():
            if key in updated:
                updated = updated.replace(key, val)
        if updated != full_text:
            if p.runs:
                p.runs[0].text = updated
                for r in p.runs[1:]:
                    r.text = ""
            else:
                p.text = updated

    for p in doc.paragraphs:
        _replace_in_paragraph(p)
    for tbl in doc.tables:
        for row in tbl.rows:
            for cell in row.cells:
                for p in cell.paragraphs:
                    _replace_in_paragraph(p)


def export_sop_docx(
    draft_markdown_or_html: str,
    template_path: Optional[str] = None,
    title: str = "Draft SOP",
    metadata: Optional[dict] = None,
    is_html: bool = False,
) -> bytes:
    """Export an SOP draft to editable .docx bytes, optionally inheriting a Bank .docx template."""
    html_str = (
        draft_markdown_or_html
        if is_html
        else markdown_to_sop_html(draft_markdown_or_html, draft_banner=False)
    )
    # Strip any web-only banner div before converting to DOCX (we add native DOCX notice + header)
    html_clean = re.sub(
        r'<div[^>]*class="sop-draft-banner"[^>]*>.*?</div>',
        "",
        html_str or "",
        flags=re.DOTALL | re.IGNORECASE,
    )

    if template_path and os.path.exists(template_path):
        doc = docx.Document(template_path)
        _replace_placeholders_in_doc(doc, title=title, metadata=metadata)
        # Keep existing template tables (e.g. metadata/approval header table),
        # remove template body placeholder paragraphs before appending rendered SOP content.
        for p in list(doc.paragraphs):
            p._p.getparent().remove(p._p)
        _prepend_draft_notice_box(doc, title=title, metadata=metadata)
        root = lhtml.fragment_fromstring(f"<div>{html_clean}</div>")
        html_docx._fill_container(root, doc, doc)
    else:
        doc = html_docx.build_docx(html_clean)
        _prepend_draft_notice_box(doc, title=title, metadata=metadata)

    _apply_draft_running_header(doc)

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def export_compliance_matrix_docx(matrix_result: dict[str, Any]) -> bytes:
    """Export Case 10 Regulatory Compliance Mapping matrix as a Landscape A4 .docx table."""
    doc = docx.Document()
    for sec in doc.sections:
        sec.orientation = WD_ORIENT.LANDSCAPE
        sec.page_width = Cm(29.7)
        sec.page_height = Cm(21.0)
        sec.top_margin = Cm(1.5)
        sec.bottom_margin = Cm(1.5)
        sec.left_margin = Cm(1.5)
        sec.right_margin = Cm(1.5)

    try:
        normal = doc.styles["Normal"]
        normal.font.name = "Arial"
        normal.font.size = Pt(9.0)
    except Exception:
        pass

    _apply_draft_running_header(doc)
    title = matrix_result.get("title") or "Matriks Pemetaan Kepatuhan Regulasi vs SOP Internal"
    _prepend_draft_notice_box(doc, title=title)

    h = doc.add_heading(title, level=1)
    h.paragraph_format.space_before = Pt(8)
    h.paragraph_format.space_after = Pt(4)

    summary = matrix_result.get("summary") or {}
    p_sum = doc.add_paragraph(
        f"Ringkasan Status — Terpenuhi: {summary.get('Terpenuhi', 0)} | "
        f"Sebagian: {summary.get('Sebagian', 0)} | "
        f"Belum Diatur: {summary.get('Belum Diatur', 0)} | "
        f"Perlu Verifikasi: {summary.get('Perlu Verifikasi', 0)}"
    )
    p_sum.paragraph_format.space_after = Pt(8)

    columns = [
        ("pasal_ketentuan", "Pasal / Ketentuan"),
        ("kewajiban", "Kewajiban Regulasi"),
        ("dokumen_internal", "Dokumen Internal"),
        ("bagian_sop", "Bagian SOP"),
        ("status", "Status"),
        ("bukti_pendukung", "Bukti Pendukung"),
        ("gap", "Gap"),
        ("rekomendasi", "Rekomendasi"),
    ]
    rows = matrix_result.get("rows") or []
    tbl = doc.add_table(rows=1 + len(rows), cols=len(columns))
    tbl.style = "Table Grid"
    tbl.alignment = WD_TABLE_ALIGNMENT.CENTER

    for c_idx, (_, label) in enumerate(columns):
        cell = tbl.rows[0].cells[c_idx]
        _set_cell_shading(cell, "1E3A5F")
        p = cell.paragraphs[0]
        r = p.add_run(label)
        r.bold = True
        r.font.size = Pt(8.5)
        r.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)

    status_fills = {
        "Terpenuhi": "DCFCE7",
        "Sebagian": "FEF9C3",
        "Belum Diatur": "FEE2E2",
        "Perlu Verifikasi": "E0E7FF",
    }

    for r_idx, row_data in enumerate(rows, start=1):
        for c_idx, (key, _) in enumerate(columns):
            cell = tbl.rows[r_idx].cells[c_idx]
            val = str(row_data.get(key) or "-")
            p = cell.paragraphs[0]
            r = p.add_run(val)
            r.font.size = Pt(8.0)
            if key == "status":
                r.bold = True
                fill = status_fills.get(val)
                if fill:
                    _set_cell_shading(cell, fill)

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def export_revision_comparison_docx(run_data: dict[str, Any]) -> bytes:
    """Export Landscape A4 Matriks Sandingan (Lama vs. Usulan Baru) DOCX with mandatory draft watermark."""
    from docx import Document
    from docx.enum.section import WD_ORIENT
    from docx.shared import Cm, Pt, RGBColor

    doc = Document()
    sec = doc.sections[0]
    sec.orientation = WD_ORIENT.LANDSCAPE
    sec.page_width, sec.page_height = Cm(29.7), Cm(21.0)
    sec.top_margin = Cm(1.8)
    sec.bottom_margin = Cm(1.8)
    sec.left_margin = Cm(1.8)
    sec.right_margin = Cm(1.8)

    # Mandatory running header
    hdr = sec.header
    hp = hdr.paragraphs[0]
    hrun = hp.add_run(DRAFT_WATERMARK_TEXT)
    hrun.bold = True
    hrun.font.size = Pt(8.5)
    hrun.font.color.rgb = RGBColor(0xB9, 0x1C, 0x1C)

    # Red Draft Notice box
    notice_tbl = doc.add_table(rows=1, cols=1)
    notice_tbl.style = "Table Grid"
    ncell = notice_tbl.cell(0, 0)
    np = ncell.paragraphs[0]
    nrun = np.add_run(
        f"{DRAFT_WATERMARK_TEXT}\n"
        "Dokumen Matriks Sandingan ini merupakan usulan kajian perubahan dan belum disahkan."
    )
    nrun.bold = True
    nrun.font.size = Pt(9.5)
    nrun.font.color.rgb = RGBColor(0x99, 0x1B, 0x1B)

    title = str(run_data.get("title") or "Matriks Sandingan Revisi SOP")
    doc.add_heading(f"Matriks Sandingan & Kajian Perubahan: {title}", level=1)

    # Section 1: Ringkasan Kajian Perubahan Regulasi
    doc.add_heading("1. Ringkasan Kajian Perubahan Regulasi", level=2)
    reg_changes = run_data.get("regulatory_changes_summary") or []
    t1 = doc.add_table(rows=1, cols=4)
    t1.style = "Table Grid"
    for idx, htext in enumerate(["Jenis Perubahan", "Ketentuan Lama", "Ketentuan Baru", "Dasar Regulasi"]):
        t1.rows[0].cells[idx].text = htext
    for rc in reg_changes:
        row_cells = t1.add_row().cells
        row_cells[0].text = str(rc.get("change_type") or "-")
        row_cells[1].text = str(rc.get("old_provision") or "-")
        row_cells[2].text = str(rc.get("new_provision") or "-")
        row_cells[3].text = str(rc.get("basis") or "-")

    # Section 2: Matriks Sandingan (Lama vs. Usulan Baru)
    doc.add_heading("2. Matriks Sandingan Ketentuan (Lama vs. Usulan Baru)", level=2)
    revisions = run_data.get("revisions") or []
    t2 = doc.add_table(rows=1, cols=5)
    t2.style = "Table Grid"
    for idx, htext in enumerate(
        ["Bagian SOP", "Ketentuan Lama", "Usulan Ketentuan Baru", "Dasar Regulasi", "Alasan Perubahan"]
    ):
        t2.rows[0].cells[idx].text = htext
    for rev in revisions:
        row_cells = t2.add_row().cells
        row_cells[0].text = str(rev.get("section_title") or rev.get("section_id") or "-")
        row_cells[1].text = str(rev.get("before_text") or "-")
        row_cells[2].text = str(rev.get("after_text") or rev.get("proposed_redaction") or "-")
        row_cells[3].text = f"{rev.get('old_regulation_ref') or '-'} -> {rev.get('new_regulation_ref') or '-'}"
        row_cells[4].text = str(rev.get("change_reason") or "-")

    # Section 3: Blok Persetujuan / Paraf
    doc.add_heading("3. Blok Persetujuan / Paraf (Placeholder)", level=2)
    t3 = doc.add_table(rows=2, cols=3)
    t3.style = "Table Grid"
    for idx, htext in enumerate(["Disusun Oleh", "Diperiksa Oleh", "Disetujui Oleh"]):
        t3.rows[0].cells[idx].text = htext
        t3.rows[1].cells[idx].text = "\n\n(Nama / Jabatan / Tanggal)"

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()
