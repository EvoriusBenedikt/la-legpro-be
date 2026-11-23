"""Generate dedicated PDF and DOCX AI Recommendations & Redline Action Memos."""
from __future__ import annotations

from datetime import datetime
import html as html_lib
import io
import re
from typing import Any, Optional

import fitz  # PyMuPDF

_SEG_RE = re.compile(r"\[seg_\d+\]\s*", re.IGNORECASE)


def _clean_plain(raw: Any) -> str:
    if not raw:
        return ""
    txt = _SEG_RE.sub("", str(raw)).strip()
    return re.sub(r"[ \t]{2,}", " ", txt)


def _clean_html(raw: Any) -> str:
    txt = _clean_plain(raw)
    if not txt:
        return ""
    return html_lib.escape(txt).replace("\n", "<br/>")


def _active_gaps(gaps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        g for g in (gaps or [])
        if str(g.get("resolution_status") or "open").lower() != "dismissed"
    ]


def _active_recommendations(recs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        r for r in (recs or [])
        if str(r.get("state") or "pending").lower() != "dismissed"
    ]


def build_recommendations_html(
    filename: str,
    contract_type: str,
    summary: dict[str, Any],
    missing_clauses: list[dict[str, Any]],
    recommendations: list[dict[str, Any]],
    locale: str = "id",
) -> str:
    """Build the 3-part AI Recommendations & Redline Action Memo HTML for fitz.Story."""
    is_en = (locale or "").lower().startswith("en")
    summary = summary or {}
    gaps = _active_gaps(missing_clauses)
    recs = _active_recommendations(recommendations)

    fatal_recs = [r for r in recs if str(r.get("status") or "").upper() == "FATAL"]
    risk_recs = [r for r in recs if str(r.get("status") or "").upper() != "FATAL"]
    applied_recs = [r for r in recs if str(r.get("state") or "").lower() == "applied"]
    pending_recs = [r for r in recs if str(r.get("state") or "pending").lower() != "applied"]

    doc_type = _clean_html(contract_type or summary.get("detected_contract_type") or summary.get("jenis_dokumen") or "GENERAL")
    pihak_1 = _clean_html(summary.get("pihak_pertama") or "—")
    pihak_2 = _clean_html(summary.get("pihak_kedua") or "—")
    gen_date = datetime.now().strftime("%Y-%m-%d %H:%M")

    # Part I — Potential Missing & Incomplete Clauses
    gap_cards: list[str] = []
    if not gaps:
        gap_cards.append(
            f'<p style="color:#065f46; font-size:9.5pt;">'
            f'{"No missing or incomplete clauses detected for this contract archetype." if is_en else "Tidak ada klausul hilang atau belum lengkap yang ditemukan untuk tipe kontrak ini."}'
            f'</p>'
        )
    for idx, g in enumerate(gaps, start=1):
        det = str(g.get("detection_state") or "missing").lower()
        det_label = (
            ("INCOMPLETE" if is_en else "BELUM LENGKAP")
            if "incomplete" in det or "vague" in det
            else ("MISSING" if is_en else "TIDAK ADA")
        )
        cat = _clean_html(str(g.get("category") or "commercial").upper())
        sev = _clean_html(str(g.get("severity") or "medium").upper())
        res_st = str(g.get("resolution_status") or "open").lower()
        res_badge = (
            f'<span style="color:#065f46; background-color:#d1fae5; padding:1pt 5pt; font-size:7.5pt; font-weight:bold;">'
            f'{"ADDRESSED" if is_en else "TERATASI"}</span>'
            if res_st == "addressed"
            else ""
        )
        title = _clean_html(
            (g.get("clause_title") if is_en else (g.get("clause_title_id") or g.get("clause_title")))
            or f"Clause #{idx}"
        )
        why = _clean_html(g.get("why_dangerous") or "")
        excerpt = _clean_html(g.get("evidence_excerpt") or "")
        guidance = _clean_html(g.get("advisory_guidance") or "")
        anchor = _clean_html(g.get("suggested_insertion_anchor") or "")
        elements = g.get("recommended_elements") or []
        elem_html = "".join(
            f'<div style="color:#1e293b; font-size:8.5pt; margin-bottom:2pt;">• {_clean_html(el)}</div>'
            for el in elements if _clean_plain(el)
        )

        excerpt_block = (
            f'<div style="margin-top:5pt; padding:6pt; background-color:#fffbeb; border-left:2.5pt solid #d97706; font-size:8.5pt; color:#92400e;">'
            f'<i>"{excerpt}"</i></div>'
            if excerpt else ""
        )
        loc_label = "Suggested location" if is_en else "Lokasi sisip"
        guidance_html = (
            f'<div style="font-size:8.5pt; color:#1e293b; margin-bottom:4pt;">{guidance}</div>'
            if guidance else ""
        )
        anchor_html = (
            f'<div style="font-size:8pt; color:#475569; margin-top:4pt;"><b>{loc_label}:</b> {anchor}</div>'
            if anchor else ""
        )
        terms_block = (
            f'<div style="margin-top:6pt; padding:6pt; background-color:#f8fafc; border:0.5pt solid #e2e8f0;">'
            f'<div style="font-size:8pt; font-weight:bold; color:#334155; margin-bottom:3pt;">'
            f'{"RECOMMENDED TERMS TO COVER" if is_en else "KETENTUAN YANG DIREKOMENDASIKAN"}</div>'
            f'{guidance_html}'
            f'{elem_html}'
            f'{anchor_html}'
            f'</div>'
            if (guidance or elem_html or anchor) else ""
        )

        why_html = f'<div style="font-size:8.8pt; color:#334155;">{why}</div>' if why else ""
        gap_cards.append(
            f'<div style="border:1pt solid #fde68a; background-color:#fffdf5; padding:8pt; margin-bottom:8pt;">'
            f'<div style="margin-bottom:4pt;">'
            f'<span style="color:#92400e; background-color:#fef3c7; padding:1pt 5pt; font-size:7.5pt; font-weight:bold;">{det_label}</span> '
            f'<span style="color:#1e40af; background-color:#dbeafe; padding:1pt 5pt; font-size:7.5pt; font-weight:bold;">{cat}</span> '
            f'<span style="color:#9a3412; font-size:7.5pt; font-weight:bold;">{sev}</span> '
            f'{res_badge}'
            f'</div>'
            f'<div style="font-size:10pt; font-weight:bold; color:#0f172a; margin-bottom:3pt;">{idx}. {title}</div>'
            f'{why_html}'
            f'{excerpt_block}'
            f'{terms_block}'
            f'</div>'
        )

    # Part II — Clause Revision Redlines (Fatal & At-Risk)
    rec_cards: list[str] = []
    if not recs:
        rec_cards.append(
            f'<p style="color:#065f46; font-size:9.5pt;">'
            f'{"No fatal or at-risk clause revisions required." if is_en else "Tidak ada rekomendasi revisi klausul fatal atau beresiko."}'
            f'</p>'
        )
    for idx, r in enumerate(recs, start=1):
        st = str(r.get("status") or "BERESIKO").upper()
        is_fatal = st == "FATAL"
        st_fg, st_bg = ("#991b1b", "#fee2e2") if is_fatal else ("#92400e", "#fef3c7")
        st_label = ("FATAL" if is_fatal else ("AT RISK" if is_en else "BERESIKO"))

        state = str(r.get("state") or "pending").lower()
        state_fg, state_bg = ("#065f46", "#d1fae5") if state == "applied" else ("#1e40af", "#dbeafe")
        state_label = (
            ("APPLIED" if is_en else "DITERAPKAN")
            if state == "applied"
            else ("PENDING REVIEW" if is_en else "PERLU DITINJAU")
        )

        pasal = _clean_html(r.get("pasal") or f"Clause #{idx}")
        explanation = _clean_html(r.get("explanation") or "")
        regulation = _clean_html(r.get("regulation") or "")
        advisory = _clean_html(r.get("advisoryNote") or "")
        orig = _clean_html(r.get("originalText") or "—")
        rev = _clean_html(r.get("suggestedRevision") or "—")

        risk_lbl = "Risk Analysis" if is_en else "Analisis Risiko"
        ref_lbl = "Legal Reference" if is_en else "Dasar Regulasi"
        adv_lbl = "Advisory Note" if is_en else "Catatan Hukum"
        exp_html = (
            f'<div style="font-size:8.8pt; color:#334155; margin-bottom:4pt;"><b>{risk_lbl}:</b> {explanation}</div>'
            if explanation else ""
        )
        reg_html = (
            f'<div style="font-size:8.2pt; color:#475569; margin-bottom:4pt;"><b>{ref_lbl}:</b> {regulation}</div>'
            if regulation else ""
        )
        adv_html = (
            f'<div style="font-size:8.2pt; color:#475569; margin-bottom:5pt;"><b>{adv_lbl}:</b> {advisory}</div>'
            if advisory else ""
        )

        rec_cards.append(
            f'<div style="border:1pt solid #cbd5e1; background-color:#ffffff; padding:8pt; margin-bottom:9pt;">'
            f'<div style="margin-bottom:4pt;">'
            f'<span style="font-size:10pt; font-weight:bold; color:#0f172a;">{idx}. {pasal}</span> '
            f'<span style="color:{st_fg}; background-color:{st_bg}; padding:1pt 5pt; font-size:7.5pt; font-weight:bold;">{st_label}</span> '
            f'<span style="color:{state_fg}; background-color:{state_bg}; padding:1pt 5pt; font-size:7.5pt; font-weight:bold;">{state_label}</span>'
            f'</div>'
            f'{exp_html}'
            f'{reg_html}'
            f'{adv_html}'
            f'<table style="width:100%; border-collapse:collapse; margin-top:4pt;">'
            f'<tr>'
            f'<td style="width:50%; padding:6pt; background-color:#fef2f2; border:0.5pt solid #fecaca; vertical-align:top;">'
            f'<div style="font-size:7.5pt; font-weight:bold; color:#991b1b; margin-bottom:3pt;">'
            f'{"ORIGINAL CLAUSE" if is_en else "KLAUSUL ASLI"}</div>'
            f'<div style="font-size:8.5pt; color:#1e293b;">{orig}</div>'
            f'</td>'
            f'<td style="width:50%; padding:6pt; background-color:#ecfdf5; border:0.5pt solid #a7f3d0; vertical-align:top;">'
            f'<div style="font-size:7.5pt; font-weight:bold; color:#065f46; margin-bottom:3pt;">'
            f'{"AI RECOMMENDED REVISION" if is_en else "REKOMENDASI REVISI AI"}</div>'
            f'<div style="font-size:8.5pt; color:#064e3b;">{rev}</div>'
            f'</td>'
            f'</tr>'
            f'</table>'
            f'</div>'
        )

    return f"""
    <html>
    <body style="font-family: sans-serif; color: #0f172a; line-height: 1.38;">
      <div style="border-bottom: 2pt solid #1e3a8a; padding-bottom: 8pt; margin-bottom: 10pt;">
        <div style="font-size: 8pt; font-weight: bold; color: #1e40af; letter-spacing: 0.5pt;">
          {"AI RECOMMENDATIONS & REDLINE ACTION MEMO" if is_en else "MEMO REKOMENDASI AI & REVISI KLAUSUL"}
        </div>
        <h1 style="font-size: 15pt; color: #0f172a; margin: 3pt 0;">{_clean_html(filename)}</h1>
        <div style="font-size: 8.5pt; color: #475569;">
          <b>{"Archetype" if is_en else "Tipe Kontrak"}:</b> {doc_type} ·
          <b>{"Parties" if is_en else "Para Pihak"}:</b> {pihak_1} &amp; {pihak_2} ·
          <b>{"Exported" if is_en else "Diekspor"}:</b> {gen_date}
        </div>
      </div>

      <table style="width: 100%; border-collapse: collapse; margin-bottom: 12pt;">
        <tr>
          <td style="width: 33.3%; padding: 7pt; background-color: #fffbeb; border: 1pt solid #fde68a; vertical-align: top;">
            <div style="font-size: 7.5pt; font-weight: bold; color: #92400e;">
              {"MISSING / INCOMPLETE CLAUSES" if is_en else "KLAUSUL HILANG / BELUM LENGKAP"}
            </div>
            <div style="font-size: 16pt; font-weight: bold; color: #b45309; margin: 2pt 0;">{len(gaps)}</div>
            <div style="font-size: 8pt; color: #78350f;">
              {"Contract gap checklist" if is_en else "Daftar celah klausul kontrak"}
            </div>
          </td>
          <td style="width: 33.3%; padding: 7pt; background-color: #fef2f2; border: 1pt solid #fecaca; vertical-align: top;">
            <div style="font-size: 7.5pt; font-weight: bold; color: #991b1b;">
              {"CLAUSE REDLINES" if is_en else "REKOMENDASI REVISI KLAUSUL"}
            </div>
            <div style="font-size: 16pt; font-weight: bold; color: #991b1b; margin: 2pt 0;">{len(recs)}</div>
            <div style="font-size: 8pt; color: #7f1d1d;">
              <b>{len(fatal_recs)} Fatal</b> · <b>{len(risk_recs)} {"At Risk" if is_en else "Beresiko"}</b>
            </div>
          </td>
          <td style="width: 33.3%; padding: 7pt; background-color: #f0fdf4; border: 1pt solid #bbf7d0; vertical-align: top;">
            <div style="font-size: 7.5pt; font-weight: bold; color: #065f46;">
              {"REVIEW PROGRESS" if is_en else "STATUS PENINJAUAN"}
            </div>
            <div style="font-size: 16pt; font-weight: bold; color: #065f46; margin: 2pt 0;">{len(applied_recs)}/{len(recs)}</div>
            <div style="font-size: 8pt; color: #064e3b;">
              {len(applied_recs)} {"Applied" if is_en else "Diterapkan"} · {len(pending_recs)} {"Pending" if is_en else "Perlu Ditinjau"}
            </div>
          </td>
        </tr>
      </table>

      <h2 style="font-size: 11.5pt; color: #0f172a; border-bottom: 1pt solid #cbd5e1; padding-bottom: 3pt;">
        I. {"Potential Missing & Incomplete Clauses" if is_en else "Potensi Klausul Hilang & Belum Lengkap"} ({len(gaps)})
      </h2>
      {"".join(gap_cards)}

      <h2 style="font-size: 11.5pt; color: #0f172a; border-bottom: 1pt solid #cbd5e1; padding-bottom: 3pt; margin-top: 12pt;">
        II. {"Clause Revision Redlines (Fatal & At-Risk)" if is_en else "Rekomendasi Revisi Klausul (Fatal & Beresiko)"} ({len(recs)})
      </h2>
      {"".join(rec_cards)}
    </body>
    </html>
    """


def generate_recommendations_pdf(
    filename: str,
    contract_type: str,
    summary: dict[str, Any],
    missing_clauses: Optional[list[dict[str, Any]]] = None,
    recommendations: Optional[list[dict[str, Any]]] = None,
    locale: str = "id",
) -> bytes:
    """Render the 3-part AI Recommendations & Redline Action Memo into an A4 PDF."""
    html_str = build_recommendations_html(
        filename=filename,
        contract_type=contract_type,
        summary=summary or {},
        missing_clauses=missing_clauses or [],
        recommendations=recommendations or [],
        locale=locale,
    )

    buf = io.BytesIO()
    writer = fitz.DocumentWriter(buf)
    mediabox = fitz.paper_rect("a4")
    where = mediabox + (36, 36, -36, -42)
    story = fitz.Story(html=html_str)

    more = 1
    while more:
        device = writer.begin_page(mediabox)
        more, _ = story.place(where)
        story.draw(device)
        writer.end_page()
    writer.close()

    doc = fitz.open(stream=buf.getvalue(), filetype="pdf")
    total_pages = len(doc)
    is_en = (locale or "").lower().startswith("en")
    for idx, page in enumerate(doc, start=1):
        footer_left = "AI RECOMMENDATIONS & REDLINE MEMO" if is_en else "MEMO REKOMENDASI AI & REVISI KLAUSUL"
        footer_right = f"Page {idx} of {total_pages}" if is_en else f"Halaman {idx} dari {total_pages}"
        page.insert_text(
            fitz.Point(36, mediabox.height - 20),
            footer_left,
            fontsize=7.5,
            color=(0.4, 0.45, 0.52),
        )
        page.insert_text(
            fitz.Point(mediabox.width - 110, mediabox.height - 20),
            footer_right,
            fontsize=7.5,
            color=(0.4, 0.45, 0.52),
        )

    out_bytes = doc.tobytes(deflate=True)
    doc.close()
    return out_bytes


def generate_recommendations_docx(
    filename: str,
    contract_type: str,
    summary: dict[str, Any],
    missing_clauses: Optional[list[dict[str, Any]]] = None,
    recommendations: Optional[list[dict[str, Any]]] = None,
    locale: str = "id",
) -> bytes:
    """Render the 3-part AI Recommendations & Redline Action Memo into an editable Word (.docx)."""
    from docx import Document
    from docx.shared import Pt, RGBColor

    is_en = (locale or "").lower().startswith("en")
    summary = summary or {}
    gaps = _active_gaps(missing_clauses or [])
    recs = _active_recommendations(recommendations or [])

    fatal_recs = [r for r in recs if str(r.get("status") or "").upper() == "FATAL"]
    risk_recs = [r for r in recs if str(r.get("status") or "").upper() != "FATAL"]
    applied_recs = [r for r in recs if str(r.get("state") or "").lower() == "applied"]
    pending_recs = [r for r in recs if str(r.get("state") or "pending").lower() != "applied"]

    doc = Document()
    title_text = "AI Recommendations & Redline Action Memo" if is_en else "Memo Rekomendasi AI & Revisi Klausul"
    heading = doc.add_heading(title_text, level=0)
    for run in heading.runs:
        run.font.color.rgb = RGBColor(0x1E, 0x3A, 0x8A)

    sub = doc.add_paragraph()
    r_file = sub.add_run(f"{_clean_plain(filename)}\n")
    r_file.bold = True
    r_file.font.size = Pt(12)

    doc_type = _clean_plain(contract_type or summary.get("detected_contract_type") or summary.get("jenis_dokumen") or "GENERAL")
    pihak_1 = _clean_plain(summary.get("pihak_pertama") or "—")
    pihak_2 = _clean_plain(summary.get("pihak_kedua") or "—")
    gen_date = datetime.now().strftime("%Y-%m-%d %H:%M")

    meta_line = (
        f"Archetype: {doc_type}  |  Parties: {pihak_1} & {pihak_2}  |  Exported: {gen_date}"
        if is_en
        else f"Tipe Kontrak: {doc_type}  |  Para Pihak: {pihak_1} & {pihak_2}  |  Diekspor: {gen_date}"
    )
    r_meta = sub.add_run(meta_line)
    r_meta.font.size = Pt(9.5)
    r_meta.font.color.rgb = RGBColor(0x47, 0x55, 0x69)

    # Part 0: Summary table
    sum_table = doc.add_table(rows=2, cols=3)
    sum_table.style = "Table Grid"
    headers = (
        ["Missing / Incomplete Clauses", "Clause Redlines (Fatal / At-Risk)", "Review Progress (Applied / Pending)"]
        if is_en
        else ["Klausul Hilang / Belum Lengkap", "Revisi Klausul (Fatal / Beresiko)", "Status Peninjauan (Diterapkan / Pending)"]
    )
    values = [
        str(len(gaps)),
        f"{len(recs)} ({len(fatal_recs)} Fatal, {len(risk_recs)} {'At Risk' if is_en else 'Beresiko'})",
        f"{len(applied_recs)} {'Applied' if is_en else 'Diterapkan'} / {len(pending_recs)} {'Pending' if is_en else 'Perlu Ditinjau'}",
    ]
    for col_idx, text in enumerate(headers):
        cell_p = sum_table.rows[0].cells[col_idx].paragraphs[0]
        run = cell_p.add_run(text)
        run.bold = True
        run.font.size = Pt(9)
    for col_idx, text in enumerate(values):
        cell_p = sum_table.rows[1].cells[col_idx].paragraphs[0]
        run = cell_p.add_run(text)
        run.bold = True
        run.font.size = Pt(10.5)

    # Part I: Missing & Incomplete Clauses
    doc.add_heading(
        f"I. {'Potential Missing & Incomplete Clauses' if is_en else 'Potensi Klausul Hilang & Belum Lengkap'} ({len(gaps)})",
        level=1,
    )
    if not gaps:
        doc.add_paragraph(
            "No missing or incomplete clauses detected."
            if is_en else "Tidak ada klausul hilang atau belum lengkap yang ditemukan."
        )
    for idx, g in enumerate(gaps, start=1):
        det = str(g.get("detection_state") or "missing").lower()
        det_label = (
            ("INCOMPLETE" if is_en else "BELUM LENGKAP")
            if "incomplete" in det or "vague" in det
            else ("MISSING" if is_en else "TIDAK ADA")
        )
        cat = _clean_plain(str(g.get("category") or "commercial").upper())
        sev = _clean_plain(str(g.get("severity") or "medium").upper())
        title = _clean_plain(
            (g.get("clause_title") if is_en else (g.get("clause_title_id") or g.get("clause_title")))
            or f"Clause #{idx}"
        )

        h2 = doc.add_heading(f"{idx}. {title} [{det_label} | {cat} | {sev}]", level=2)
        for run in h2.runs:
            run.font.size = Pt(11)

        why = _clean_plain(g.get("why_dangerous") or "")
        if why:
            doc.add_paragraph(why)

        excerpt = _clean_plain(g.get("evidence_excerpt") or "")
        if excerpt:
            p_ex = doc.add_paragraph()
            r_ex = p_ex.add_run(f'"{excerpt}"')
            r_ex.italic = True
            r_ex.font.color.rgb = RGBColor(0x92, 0x40, 0x0E)

        guidance = _clean_plain(g.get("advisory_guidance") or "")
        if guidance:
            p_g = doc.add_paragraph()
            r_gl = p_g.add_run(
                ("Recommended Terms to Cover: " if is_en else "Ketentuan yang Direkomendasikan: ")
            )
            r_gl.bold = True
            p_g.add_run(guidance)

        for el in (g.get("recommended_elements") or []):
            clean_el = _clean_plain(el)
            if clean_el:
                doc.add_paragraph(clean_el, style="List Bullet")

        anchor = _clean_plain(g.get("suggested_insertion_anchor") or "")
        if anchor:
            p_a = doc.add_paragraph()
            r_al = p_a.add_run("Suggested Location: " if is_en else "Lokasi Sisip: ")
            r_al.bold = True
            p_a.add_run(anchor)

    # Part II: Clause Revision Redlines
    doc.add_heading(
        f"II. {'Clause Revision Redlines (Fatal & At-Risk)' if is_en else 'Rekomendasi Revisi Klausul (Fatal & Beresiko)'} ({len(recs)})",
        level=1,
    )
    if not recs:
        doc.add_paragraph(
            "No fatal or at-risk clause revisions required."
            if is_en else "Tidak ada rekomendasi revisi klausul fatal atau beresiko."
        )
    for idx, r in enumerate(recs, start=1):
        st = str(r.get("status") or "BERESIKO").upper()
        state = str(r.get("state") or "pending").lower()
        state_label = (
            ("APPLIED" if is_en else "DITERAPKAN")
            if state == "applied"
            else ("PENDING" if is_en else "PERLU DITINJAU")
        )
        pasal = _clean_plain(r.get("pasal") or f"Clause #{idx}")

        h2 = doc.add_heading(f"{idx}. {pasal} [{st} | {state_label}]", level=2)
        for run in h2.runs:
            run.font.size = Pt(11)

        explanation = _clean_plain(r.get("explanation") or "")
        if explanation:
            p_exp = doc.add_paragraph()
            r_el = p_exp.add_run("Risk Analysis: " if is_en else "Analisis Risiko: ")
            r_el.bold = True
            p_exp.add_run(explanation)

        regulation = _clean_plain(r.get("regulation") or "")
        if regulation:
            p_reg = doc.add_paragraph()
            r_rl = p_reg.add_run("Legal Reference: " if is_en else "Dasar Regulasi: ")
            r_rl.bold = True
            p_reg.add_run(regulation)

        advisory = _clean_plain(r.get("advisoryNote") or "")
        if advisory:
            p_adv = doc.add_paragraph()
            r_al = p_adv.add_run("Advisory Note: " if is_en else "Catatan Hukum: ")
            r_al.bold = True
            p_adv.add_run(advisory)

        tbl = doc.add_table(rows=2, cols=2)
        tbl.style = "Table Grid"
        hdr_orig = tbl.rows[0].cells[0].paragraphs[0].add_run(
            "ORIGINAL CLAUSE" if is_en else "KLAUSUL ASLI"
        )
        hdr_orig.bold = True
        hdr_orig.font.size = Pt(8.5)
        hdr_orig.font.color.rgb = RGBColor(0x99, 0x1B, 0x1B)

        hdr_rev = tbl.rows[0].cells[1].paragraphs[0].add_run(
            "AI RECOMMENDED REVISION" if is_en else "REKOMENDASI REVISI AI"
        )
        hdr_rev.bold = True
        hdr_rev.font.size = Pt(8.5)
        hdr_rev.font.color.rgb = RGBColor(0x06, 0x5F, 0x46)

        tbl.rows[1].cells[0].paragraphs[0].add_run(_clean_plain(r.get("originalText") or "—"))
        tbl.rows[1].cells[1].paragraphs[0].add_run(_clean_plain(r.get("suggestedRevision") or "—"))
        doc.add_paragraph()

    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()
