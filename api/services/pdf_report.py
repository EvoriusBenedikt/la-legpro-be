"""Generate a structured, selectable multi-page PDF Legal Audit Report using WeasyPrint."""
from __future__ import annotations

from datetime import datetime
import html as html_lib
import re
from typing import Any, Optional

_SEG_RE = re.compile(r"\[seg_\d+\]\s*", re.IGNORECASE)


def _strict_no_network_fetcher(url: str, *args, **kwargs):
    """Block all outbound network/file fetches from WeasyPrint to prevent SSRF."""
    if url.startswith("data:"):
        import weasyprint
        return weasyprint.default_url_fetcher(url, *args, **kwargs)
    raise ValueError(f"Blocked external/file URL fetch in audit PDF renderer: {url}")


def _clean_text(raw: Any) -> str:
    if not raw:
        return ""
    txt = _SEG_RE.sub("", str(raw)).strip()
    txt = re.sub(r"[ \t]{2,}", " ", txt)
    return html_lib.escape(txt).replace("\n", "<br/>")


def _css_safe_string(text: str) -> str:
    return re.sub(r'["\\\r\n]+', " ", text or "").strip()


def _status_badge_style(status: str) -> tuple[str, str]:
    st = (status or "").upper()
    if st == "FATAL":
        return "#991b1b", "#fee2e2"
    if st == "BERESIKO":
        return "#92400e", "#fef3c7"
    if st == "SESUAI":
        return "#065f46", "#d1fae5"
    return "#374151", "#f3f4f6"


def _status_label(status: str, is_en: bool) -> str:
    st = (status or "").upper()
    if is_en:
        return {
            "FATAL": "FATAL",
            "BERESIKO": "AT RISK",
            "SESUAI": "COMPLIANT",
            "TIDAK DIATUR": "NOT REGULATED",
        }.get(st, st or "NOT REGULATED")
    return st or "TIDAK DIATUR"


def _pos_label(pos: str, is_en: bool) -> str:
    p = (pos or "").upper()
    if is_en:
        return {
            "MENGUNTUNGKAN": "+ Favourable",
            "MERUGIKAN": "- Unfavourable",
            "NETRAL": "= Neutral",
        }.get(p, "")
    return {
        "MENGUNTUNGKAN": "+ Menguntungkan",
        "MERUGIKAN": "- Merugikan",
        "NETRAL": "= Netral",
    }.get(p, "")


def _norm_pasal_key(label: Any) -> str:
    txt = _SEG_RE.sub("", str(label or "")).strip().lower()
    txt = re.sub(r"\s*([:\-–—])\s*", r"\1", txt)
    txt = re.sub(r"\s+", " ", txt)
    return txt


def _render_bullets(items: list[Any], prefix: str, color: str) -> str:
    if not items:
        return ""
    rows: list[str] = []
    for it in items:
        if isinstance(it, dict):
            poin = _clean_text(it.get("poin") or "")
            alasan = _clean_text(it.get("alasan") or "")
            line = f"<b>{poin}</b>" + (f": {alasan}" if alasan else "")
        else:
            line = _clean_text(it)
        if line:
            rows.append(f'<div class="bullet-item" style="color:{color};">{prefix} {line}</div>')
    return "".join(rows)


def _render_asymmetric_clause_card(
    r: dict[str, Any],
    idx: int,
    playbook_entry: Optional[dict[str, Any]],
    is_en: bool,
) -> str:
    """Render a single clause using the Asymmetric Split brief layout (40% excerpt / 60% stacked analysis)."""
    raw_status = (r.get("status") or "").upper()
    st_fg, st_bg = _status_badge_style(raw_status)
    st_lbl = _status_label(raw_status, is_en)
    pos_lbl = _pos_label(r.get("posisi_perusahaan", ""), is_en)

    raw_pasal = str(r.get("pasal") or f"Clause {idx}")
    section_pill = ""
    heading_title = _clean_text(raw_pasal)
    m_split = re.match(
        r"^\s*((?:pasal|article|section|bab|lampiran|schedule)\s+[A-Za-z0-9.\-]+)\s*[:\-–—]\s*(.+)$",
        raw_pasal,
        re.IGNORECASE,
    )
    if m_split:
        section_pill = _clean_text(m_split.group(1).strip())
        heading_title = _clean_text(m_split.group(2).strip())

    citation = _clean_text(r.get("pasal_regulasi_terkait") or "")
    orig_text = _clean_text(r.get("isi_pasal") or "")
    penjelasan = _clean_text(r.get("penjelasan") or r.get("ai_analysis") or "")
    redline = _clean_text(r.get("rekomendasi") or r.get("usulan_revisi") or "")
    advisory = _clean_text(r.get("saran_tindakan") or "")

    # Confidence from primary supporting regulation
    sup_regs = r.get("supporting_regulations") or []
    conf_note = ""
    if sup_regs and isinstance(sup_regs[0], dict):
        s0 = sup_regs[0]
        s_ref = _clean_text(f"{s0.get('jenis', '')} {s0.get('nomor', '')}".strip())
        if not citation and s_ref:
            citation = s_ref
        if isinstance(s0.get("confidence_pct"), (int, float)):
            conf_note = f" ({int(s0['confidence_pct'])}% {'confidence' if is_en else 'keyakinan'})"

    # Regulation status box
    is_reg_bad = raw_status in ("FATAL", "BERESIKO")
    reg_border = (
        "#dc2626"
        if raw_status == "FATAL"
        else ("#d97706" if raw_status == "BERESIKO" else ("#16a34a" if raw_status == "SESUAI" else "#94a3b8"))
    )
    reg_bg = (
        "#fef2f2"
        if raw_status == "FATAL"
        else ("#fffbeb" if raw_status == "BERESIKO" else ("#f0fdf4" if raw_status == "SESUAI" else "#f8fafc"))
    )
    reg_title_color = (
        "#991b1b"
        if raw_status == "FATAL"
        else ("#92400e" if raw_status == "BERESIKO" else ("#166534" if raw_status == "SESUAI" else "#475569"))
    )
    reg_heading = (
        ("REGULATION VIOLATED" if is_en else "REGULASI DILANGGAR")
        if is_reg_bad
        else (("REGULATION COMPLIANT" if is_en else "REGULASI SESUAI") if raw_status == "SESUAI" else ("REGULATION STATUS" if is_en else "STATUS REGULASI"))
    )
    reg_body_parts: list[str] = []
    if citation:
        reg_body_parts.append(f"<b>{citation}</b>{conf_note}")
    if penjelasan:
        reg_body_parts.append(penjelasan)
    if not reg_body_parts:
        reg_body_parts.append("No specific regulation conflict detected." if is_en else "Tidak ada konflik regulasi spesifik.")
    reg_body_html = " — ".join(reg_body_parts) if len(reg_body_parts) == 2 else "<br/>".join(reg_body_parts)

    # Playbook rule check box (dashed border)
    pb_findings = (playbook_entry or {}).get("rule_findings") or []
    pb_violated = [f for f in pb_findings if (f.get("status") or "").upper() == "VIOLATED"]
    legacy_violated = r.get("violated_rules") or []

    if pb_violated:
        pb_heading = "COMPANY RULE VIOLATED" if is_en else "ATURAN PERUSAHAAN DILANGGAR"
        pb_border = "#ca8a04"
        pb_bg = "#fefce8"
        pb_title_color = "#854d0e"
        pb_lines = []
        for f in pb_violated[:3]:
            ft = _clean_text(f.get("rule_title") or ("Company Rule" if is_en else "Aturan Perusahaan"))
            fc = _clean_text(f.get("category") or "")
            fe = _clean_text(f.get("explanation") or "")
            cat_str = f" ({fc})" if fc else ""
            pb_lines.append(f"<b>{ft}{cat_str}</b>" + (f" — {fe}" if fe else ""))
        pb_body_html = "<br/>".join(pb_lines)
    elif legacy_violated:
        pb_heading = "COMPANY RULE VIOLATED" if is_en else "ATURAN PERUSAHAAN DILANGGAR"
        pb_border = "#ca8a04"
        pb_bg = "#fefce8"
        pb_title_color = "#854d0e"
        pb_body_html = "<br/>".join(f"• {_clean_text(v)}" for v in legacy_violated[:3])
    elif pb_findings:
        pb_heading = "COMPANY RULE CHECK" if is_en else "CEK ATURAN PERUSAHAAN"
        pb_border = "#16a34a"
        pb_bg = "#f0fdf4"
        pb_title_color = "#166534"
        pb_body_html = (
            f"Compliant with {len(pb_findings)} Company rule(s)."
            if is_en
            else f"Mematuhi {len(pb_findings)} aturan Perusahaan."
        )
    else:
        pb_heading = "COMPANY RULE CHECK" if is_en else "ATURAN PERUSAHAAN"
        pb_border = "#94a3b8"
        pb_bg = "#f8fafc"
        pb_title_color = "#475569"
        pb_body_html = "No Company rule violation flagged." if is_en else "Tidak ada pelanggaran Aturan Perusahaan."

    # Plus for Us / Minus for Us boxes
    pros_html = _render_bullets(r.get("kelebihan") or [], "•", "#166534")
    cons_html = _render_bullets(r.get("kekurangan") or [], "•", "#991b1b")
    empty_dash = '<div class="empty-dash">—</div>'

    rec_note_html = ""
    if redline:
        rec_note_html = (
            f'<div class="analysis-box" style="margin-top:6pt; background-color:#eff6ff; border-left:2.5pt solid #2563eb; color:#1e3a8a;">'
            f'<b>{"RECOMMENDED REDLINE" if is_en else "REKOMENDASI REVISI"}:</b><br/>{redline}</div>'
        )
    elif advisory:
        rec_note_html = (
            f'<div class="analysis-box" style="margin-top:6pt; background-color:#f8fafc; border-left:2.5pt solid #64748b; color:#334155;">'
            f'<b>{"LEGAL ADVISORY" if is_en else "CATATAN TIM HUKUM"}:</b><br/>{advisory}</div>'
        )

    pill_html = f'<span class="section-pill">{section_pill}</span>' if section_pill else ""
    pos_html = f' <span class="pos-label">({pos_lbl})</span>' if pos_lbl else ""

    return (
        f'<div class="clause-card">'
        f'  <div class="clause-head">'
        f'    <table class="head-strip">'
        f'      <tr>'
        f'        <td class="head-kicker">{"LEGAL REVIEW BRIEF · CLAUSE ANALYSIS" if is_en else "RINGKASAN TINJAUAN HUKUM · ANALISIS KLAUSUL"}</td>'
        f'        <td class="head-badges">'
        f'          <span class="status-badge" style="background-color:{st_bg}; color:{st_fg};">{st_lbl}</span>{pos_html}'
        f'        </td>'
        f'      </tr>'
        f'    </table>'
        f'    <div class="clause-title-wrap">'
        f'      <div class="clause-title">{heading_title}</div>'
        f'      {pill_html}'
        f'    </div>'
        f'  </div>'
        f'  <table class="split-table">'
        f'    <colgroup>'
        f'      <col style="width:41%;" />'
        f'      <col style="width:2%;" />'
        f'      <col style="width:57%;" />'
        f'    </colgroup>'
        f'    <tr>'
        f'      <td class="excerpt-col">'
        f'        <div class="box-kicker" style="color:#475569;">{"CONTRACT CLAUSE EXCERPT" if is_en else "KUTIPAN KLAUSUL KONTRAK"}</div>'
        f'        <div class="excerpt-text">&ldquo;{orig_text or "—"}&rdquo;</div>'
        f'        {rec_note_html}'
        f'      </td>'
        f'      <td class="spacer-col"></td>'
        f'      <td class="analysis-col">'
        f'        <div class="analysis-box" style="background-color:{reg_bg}; border:1pt solid {reg_border};">'
        f'          <div class="box-kicker" style="color:{reg_title_color};">{reg_heading}</div>'
        f'          <div class="box-body">{reg_body_html}</div>'
        f'        </div>'
        f'        <div class="analysis-box" style="background-color:{pb_bg}; border:1pt dashed {pb_border};">'
        f'          <div class="box-kicker" style="color:{pb_title_color};">{pb_heading}</div>'
        f'          <div class="box-body">{pb_body_html}</div>'
        f'        </div>'
        f'        <div class="analysis-box" style="background-color:#f0fdf4; border:1pt solid #16a34a;">'
        f'          <div class="box-kicker" style="color:#15803d;">+ {"Plus for Us" if is_en else "Kelebihan untuk Kita"}</div>'
        f'          {pros_html or empty_dash}'
        f'        </div>'
        f'        <div class="analysis-box" style="background-color:#fef2f2; border:1pt solid #dc2626; margin-bottom:0;">'
        f'          <div class="box-kicker" style="color:#b91c1c;">! {"Minus for Us" if is_en else "Kekurangan untuk Kita"}</div>'
        f'          {cons_html or empty_dash}'
        f'        </div>'
        f'      </td>'
        f'    </tr>'
        f'  </table>'
        f'</div>'
    )


def build_analysis_report_html(
    filename: str,
    summary: dict[str, Any],
    results: list[dict[str, Any]],
    missing_clauses: Optional[list[dict[str, Any]]] = None,
    playbook_results: Optional[list[dict[str, Any]]] = None,
    locale: str = "id",
) -> str:
    """Assemble the Asymmetric Split Legal Audit Brief HTML for WeasyPrint."""
    is_en = (locale or "").lower().startswith("en")
    summary = summary or {}
    results = results or []
    missing_clauses = missing_clauses or []
    playbook_results = playbook_results or []

    playbook_by_pasal: dict[str, dict[str, Any]] = {}
    for pr in playbook_results:
        k = _norm_pasal_key(pr.get("pasal"))
        if k:
            playbook_by_pasal[k] = pr

    fatal_list = [r for r in results if (r.get("status") or "").upper() == "FATAL"]
    risk_list = [r for r in results if (r.get("status") or "").upper() == "BERESIKO"]
    sesuai_list = [r for r in results if (r.get("status") or "").upper() == "SESUAI"]
    unreg_list = [
        r for r in results
        if (r.get("status") or "").upper() not in ("FATAL", "BERESIKO", "SESUAI")
    ]
    action_list = fatal_list + risk_list
    other_list = sesuai_list + unreg_list

    regulated_cnt = len(fatal_list) + len(risk_list) + len(sesuai_list)
    score = summary.get("skor_kepatuhan")
    if score is None:
        score = 100 if regulated_cnt == 0 else round((len(sesuai_list) / max(regulated_cnt, 1)) * 100)

    fav_cnt = sum(1 for r in results if (r.get("posisi_perusahaan") or "").upper() == "MENGUNTUNGKAN")
    unfav_cnt = sum(1 for r in results if (r.get("posisi_perusahaan") or "").upper() == "MERUGIKAN")
    neu_cnt = max(0, len(results) - fav_cnt - unfav_cnt)
    pos_score = summary.get("skor_posisi")
    if pos_score is None:
        pos_score = round(((fav_cnt - unfav_cnt) / max(len(results), 1)) * 100)

    doc_type = _clean_text(summary.get("jenis_dokumen") or ("Contract" if is_en else "Kontrak"))
    sektor = _clean_text(summary.get("sektor_bisnis") or ("General" if is_en else "Umum"))
    pihak_1 = _clean_text(summary.get("pihak_pertama") or "—")
    pihak_2 = _clean_text(summary.get("pihak_kedua") or "—")
    pokok = _clean_text(summary.get("pokok_perjanjian") or "")
    exp_date = _clean_text(summary.get("tanggal_berakhir") or ("Not Detected" if is_en else "Tidak Terdeteksi"))
    gen_date = datetime.now().strftime("%Y-%m-%d %H:%M")

    # Section 1: Action Required (Fatal & At-Risk Clauses)
    sec1_cards: list[str] = [
        _render_asymmetric_clause_card(r, idx, playbook_by_pasal.get(_norm_pasal_key(r.get("pasal"))), is_en)
        for idx, r in enumerate(action_list, start=1)
    ]

    sec1_html = (
        "".join(sec1_cards)
        if sec1_cards
        else f'<p style="font-size:9pt; color:#065f46;">{"No Fatal or At-Risk clauses detected." if is_en else "Tidak ditemukan klausul Fatal atau Beresiko."}</p>'
    )

    # Section 2: Missing Clause Gap Analysis
    gap_cards: list[str] = []
    for g in missing_clauses:
        g_title = _clean_text(g.get("title") or g.get("clause_name") or g.get("name") or "Klausul")
        g_sev = _clean_text((g.get("severity") or g.get("priority") or "IMPORTANT").upper())
        g_why = _clean_text(g.get("reason") or g.get("explanation") or g.get("description") or "")
        g_draft = _clean_text(g.get("suggested_clause") or g.get("template_text") or g.get("recommendation") or "")
        gap_cards.append(
            f'<div class="gap-card">'
            f'  <div style="font-size:9.5pt;"><b>[{g_sev}] {g_title}</b></div>'
            + (f'  <div style="font-size:8.5pt; color:#334155; margin-top:3pt;">{g_why}</div>' if g_why else "")
            + (f'  <div class="gap-draft"><b>{"Suggested Clause" if is_en else "Usulan Klausul"}:</b><br/>{g_draft}</div>' if g_draft else "")
            + f'</div>'
        )
    sec2_html = (
        f'<h2 class="sec-heading">'
        f'2. {"Missing Clause Gap Analysis" if is_en else "Analisis Kesenjangan Klausul (Gap Analysis)"} ({len(gap_cards)})</h2>'
        + "".join(gap_cards)
        if gap_cards
        else ""
    )

    # Section 3: Complete Clause Log (Compliant & Unregulated)
    sec3_rows: list[str] = [
        _render_asymmetric_clause_card(r, idx, playbook_by_pasal.get(_norm_pasal_key(r.get("pasal"))), is_en)
        for idx, r in enumerate(other_list, start=1)
    ]

    sec3_num = "3" if gap_cards else "2"
    sec3_html = (
        f'<h2 class="sec-heading">'
        f'{sec3_num}. {"Complete Clause Log (Compliant & Unregulated)" if is_en else "Daftar Lengkap Klausul (Sesuai & Tidak Diatur)"} ({len(other_list)})</h2>'
        + ("".join(sec3_rows) if sec3_rows else f'<p style="font-size:8.5pt; color:#64748b;">—</p>')
    )

    footer_left = _css_safe_string("CONFIDENTIAL — INTERNAL LEGAL REVIEW" if is_en else "RAHASIA — TINJAUAN HUKUM INTERNAL")
    page_lbl = "Page" if is_en else "Halaman"
    of_lbl = "of" if is_en else "dari"

    return f"""<!DOCTYPE html>
<html lang="{"en" if is_en else "id"}">
<head>
  <meta charset="utf-8" />
  <style>
    @page {{
      size: A4;
      margin: 14mm 12mm 16mm 12mm;
      @bottom-left {{
        content: "{footer_left}";
        font-family: "Inter", "Noto Sans", "Segoe UI", Arial, sans-serif;
        font-size: 7.5pt;
        color: #64748b;
      }}
      @bottom-right {{
        content: "{page_lbl} " counter(page) " {of_lbl} " counter(pages);
        font-family: "Inter", "Noto Sans", "Segoe UI", Arial, sans-serif;
        font-size: 7.5pt;
        color: #64748b;
      }}
    }}

    * {{
      box-sizing: border-box;
    }}
    html, body {{
      margin: 0;
      padding: 0;
    }}
    body {{
      font-family: "Inter", "Noto Sans", "Segoe UI", Arial, sans-serif;
      color: #0f172a;
      line-height: 1.42;
      font-size: 8.5pt;
    }}
    div, p, span, td, th, b, strong {{
      overflow-wrap: anywhere;
      word-break: break-word;
    }}
    table {{
      width: 100%;
      table-layout: fixed;
      border-collapse: collapse;
    }}

    .report-header {{
      border-bottom: 2pt solid #1e3a8a;
      padding-bottom: 8pt;
      margin-bottom: 10pt;
    }}
    .kpi-table {{
      margin-bottom: 12pt;
    }}
    .kpi-cell {{
      width: 50%;
      padding: 8pt;
      background-color: #f8fafc;
      border: 1pt solid #cbd5e1;
      vertical-align: top;
    }}
    .sec-heading {{
      font-size: 11.5pt;
      color: #0f172a;
      border-bottom: 1pt solid #cbd5e1;
      padding-bottom: 3pt;
      margin: 14pt 0 8pt 0;
      break-after: avoid;
    }}

    .clause-card {{
      border: 1pt solid #cbd5e1;
      padding: 9pt;
      margin-bottom: 10pt;
      background-color: #ffffff;
      break-inside: auto;
    }}
    .clause-head {{
      break-inside: avoid;
      break-after: avoid;
    }}
    .head-strip {{
      border-bottom: 0.75pt solid #e2e8f0;
      margin-bottom: 6pt;
    }}
    .head-kicker {{
      width: 65%;
      font-size: 7pt;
      color: #64748b;
      font-weight: bold;
      letter-spacing: 0.5pt;
      padding-bottom: 4pt;
      vertical-align: middle;
    }}
    .head-badges {{
      width: 35%;
      text-align: right;
      padding-bottom: 4pt;
      vertical-align: middle;
    }}
    .status-badge {{
      display: inline-block;
      font-weight: bold;
      font-size: 7.5pt;
      padding: 1.5pt 5pt;
    }}
    .pos-label {{
      font-size: 7.5pt;
      color: #475569;
    }}
    .clause-title-wrap {{
      margin-bottom: 7pt;
    }}
    .clause-title {{
      font-size: 11pt;
      font-weight: bold;
      color: #0f172a;
      margin-bottom: 3pt;
    }}
    .section-pill {{
      display: inline-block;
      background-color: #f1f5f9;
      color: #334155;
      border: 0.75pt solid #cbd5e1;
      font-size: 7.5pt;
      font-weight: bold;
      padding: 1.5pt 6pt;
    }}

    .split-table {{
      break-inside: auto;
    }}
    .split-table tr {{
      break-inside: auto;
    }}
    .excerpt-col {{
      vertical-align: top;
      padding: 7pt;
      background-color: #f8fafc;
      border: 0.75pt solid #e2e8f0;
      border-left: 3pt solid #334155;
    }}
    .spacer-col {{
      padding: 0;
    }}
    .analysis-col {{
      vertical-align: top;
      padding: 0;
    }}
    .excerpt-text {{
      font-size: 8pt;
      color: #1e293b;
      line-height: 1.42;
    }}
    .box-kicker {{
      font-size: 7.3pt;
      font-weight: bold;
      letter-spacing: 0.4pt;
      margin-bottom: 3pt;
    }}
    .box-body {{
      font-size: 7.8pt;
      color: #1e293b;
      line-height: 1.38;
    }}
    .analysis-box {{
      padding: 6.5pt 7pt;
      margin-bottom: 5.5pt;
      break-inside: avoid;
    }}
    .bullet-item {{
      margin-bottom: 2.5pt;
      font-size: 7.8pt;
      line-height: 1.36;
    }}
    .empty-dash {{
      font-size: 8pt;
      color: #64748b;
      font-style: italic;
    }}

    .gap-card {{
      border: 1pt solid #e2e8f0;
      padding: 8pt;
      margin-bottom: 8pt;
      break-inside: avoid;
    }}
    .gap-draft {{
      font-size: 8.2pt;
      color: #065f46;
      background-color: #f0fdf4;
      padding: 5pt;
      margin-top: 4pt;
    }}
  </style>
</head>
<body>
  <div class="report-header">
    <div style="font-size: 8pt; color: #1e3a8a; font-weight: bold; letter-spacing: 0.5pt;">
      {"LEGAL COMPLIANCE & COMMERCIAL AUDIT REPORT" if is_en else "LAPORAN AUDIT KEPATUHAN HUKUM & POSISI KOMERSIAL"} · {gen_date}
    </div>
    <h1 style="font-size: 15pt; margin: 3pt 0; color: #0f172a;">{_clean_text(filename)}</h1>
    <div style="font-size: 8.5pt; color: #475569;">
      <b>{"Type" if is_en else "Jenis"}:</b> {doc_type} &nbsp;|&nbsp;
      <b>{"Sector" if is_en else "Sektor"}:</b> {sektor} &nbsp;|&nbsp;
      <b>{"Expires" if is_en else "Berakhir"}:</b> {exp_date}
    </div>
    <div style="font-size: 8.5pt; color: #334155; margin-top: 2pt;">
      <b>{"Parties" if is_en else "Para Pihak"}:</b> {pihak_1} &nbsp;↔&nbsp; {pihak_2}
    </div>
    {f'<div style="font-size: 8.5pt; color: #334155; margin-top: 3pt;">{pokok}</div>' if pokok else ''}
  </div>

  <table class="kpi-table">
    <tr>
      <td class="kpi-cell">
        <div style="font-size: 8pt; font-weight: bold; color: #475569;">
          {"COMPLIANCE SCORE" if is_en else "SKOR KEPATUHAN"}
        </div>
        <div style="font-size: 18pt; font-weight: bold; color: #1e3a8a; margin: 2pt 0;">{score}%</div>
        <div style="font-size: 8.5pt; color: #334155;">
          <b style="color:#991b1b;">{len(fatal_list)} Fatal</b> ·
          <b style="color:#92400e;">{len(risk_list)} {"At Risk" if is_en else "Beresiko"}</b> ·
          <b style="color:#065f46;">{len(sesuai_list)} {"Compliant" if is_en else "Sesuai"}</b> ·
          <span>{len(unreg_list)} {"Not Regulated" if is_en else "Tidak Diatur"}</span>
        </div>
      </td>
      <td class="kpi-cell">
        <div style="font-size: 8pt; font-weight: bold; color: #475569;">
          {"COMMERCIAL POSITION" if is_en else "POSISI KOMERSIAL"}
        </div>
        <div style="font-size: 18pt; font-weight: bold; color: #0f172a; margin: 2pt 0;">{pos_score:+d}</div>
        <div style="font-size: 8.5pt; color: #334155;">
          <b style="color:#065f46;">+{fav_cnt} {"Favourable" if is_en else "Menguntungkan"}</b> ·
          <b style="color:#991b1b;">−{unfav_cnt} {"Unfavourable" if is_en else "Merugikan"}</b> ·
          <span>={neu_cnt} {"Neutral" if is_en else "Netral"}</span>
        </div>
      </td>
    </tr>
  </table>

  <h2 class="sec-heading" style="margin-top:0;">
    1. {"Action Required — Fatal & At-Risk Clauses" if is_en else "Perlu Tindakan — Klausul Fatal & Beresiko"} ({len(action_list)})
  </h2>
  {sec1_html}
  {sec2_html}
  {sec3_html}
</body>
</html>"""


def generate_analysis_pdf(
    filename: str,
    summary: dict[str, Any],
    results: list[dict[str, Any]],
    missing_clauses: Optional[list[dict[str, Any]]] = None,
    playbook_results: Optional[list[dict[str, Any]]] = None,
    locale: str = "id",
) -> bytes:
    """Render the Legal Audit Brief HTML into an A4 multi-page PDF via WeasyPrint."""
    import weasyprint

    html_str = build_analysis_report_html(
        filename=filename,
        summary=summary,
        results=results,
        missing_clauses=missing_clauses,
        playbook_results=playbook_results,
        locale=locale,
    )
    return weasyprint.HTML(string=html_str, url_fetcher=_strict_no_network_fetcher).write_pdf()
