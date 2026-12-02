"""Legal-document chunking utilities.

(R1 bugfix 2026-09-28: this module also carried LegalDocumentParser, a
PyMuPDF + PaddleOCR/easyocr extractor. That chain was dead in every shipped
image -- the class was written against the PaddleOCR 2.x API (show_log /
use_angle_cls kwargs, .ocr()) while requirements pinned paddleocr 3.7.0, and
neither paddlepaddle nor easyocr was ever installed -- so every scanned page
silently became a "[HALAMAN BERUPA GAMBAR - OCR GAGAL]" placeholder. All PDF
text extraction now goes through services.rag_service.extract_text_hybrid
(PyMuPDF for digital pages, per-page VLM for scanned/garbled ones); see
la-legpro-doc/bug_reports.md. Only LegalChunker -- shared by every ingestion
path -- remains here.)
"""
import re


_PAGE_MARKER_RE = re.compile(r"---\s*Halaman\s+(\d+)\s*---", re.IGNORECASE)
_BAB_RE = re.compile(r"^\s*(BAB\s+[IVXLCDM\d]+(?:\s+[^\n]{0,80})?)", re.IGNORECASE)
_BAGIAN_RE = re.compile(r"^\s*(Bagian\s+(?:Kesatu|Kedua|Ketiga|Keempat|Kelima|Keenam|Ketujuh|Kedelapan|Kesembilan|Kesepuluh|[IVXLCDM\d]+)(?:\s+[^\n]{0,80})?)", re.IGNORECASE)
_PASAL_RE = re.compile(r"^\s*(Pasal\s+\d+[A-Za-z]?)\b", re.IGNORECASE)
_LAMPIRAN_RE = re.compile(r"^\s*(LAMPIRAN\s+[IVXLCDM\d]+(?:\s+[^\n]{0,80})?)", re.IGNORECASE)
_MD_HEADING_RE = re.compile(r"^\s*(#{1,4})\s+(.+)$")


def _split_preserving_tables(text: str, sentence_pattern: re.Pattern[str]) -> list[str]:
    """Split text into sentence/table units, keeping Markdown tables intact."""
    units: list[str] = []
    lines = text.splitlines()
    text_buf: list[str] = []
    table_buf: list[str] = []

    def _flush_text():
        if not text_buf:
            return
        block = "\n".join(text_buf).strip()
        text_buf.clear()
        if not block:
            return
        for part in sentence_pattern.split(block):
            s = part.strip()
            if s:
                units.append(s)

    def _flush_table():
        if not table_buf:
            return
        units.append("\n".join(table_buf).strip())
        table_buf.clear()

    for line in lines:
        stripped = line.strip()
        is_table_row = stripped.startswith("|") and stripped.endswith("|") and "|" in stripped[1:-1]
        if is_table_row:
            _flush_text()
            table_buf.append(stripped)
        else:
            if table_buf:
                _flush_table()
            text_buf.append(line)

    _flush_table()
    _flush_text()
    return units


class LegalChunker:
    def __init__(self):
        # We will split text into sentences for fine-grained chunking
        self.sentence_pattern = re.compile(r'(?<=[.!?])\s+')

    def chunk_document(self, text, doc_metadata=None, document_summary=""):
        """
        Splits the document into small indexed chunks (approx 100 tokens / 500 chars)
        but attaches a large surrounding context window (approx 400 tokens / 2000 chars)
        to the metadata for retrieval, plus structural hierarchy metadata
        (section_path, pasal_number, page_start, page_end).
        """
        units = _split_preserving_tables(text or "", self.sentence_pattern)

        # Precompute running structural state for each unit
        unit_states: list[dict] = []
        cur_bab: str | None = None
        cur_bagian: str | None = None
        cur_pasal: str | None = None
        cur_lampiran: str | None = None
        cur_heading: str | None = None
        cur_page: int | None = None

        for u in units:
            pm = _PAGE_MARKER_RE.search(u)
            if pm:
                cur_page = int(pm.group(1))
            for line in u.splitlines():
                m_lamp = _LAMPIRAN_RE.match(line)
                if m_lamp:
                    cur_lampiran = m_lamp.group(1).strip()
                    cur_bab = None
                    cur_bagian = None
                    cur_pasal = None
                    continue
                m_bab = _BAB_RE.match(line)
                if m_bab:
                    cur_bab = m_bab.group(1).strip()
                    cur_bagian = None
                    cur_pasal = None
                    continue
                m_bag = _BAGIAN_RE.match(line)
                if m_bag:
                    cur_bagian = m_bag.group(1).strip()
                    continue
                m_pasal = _PASAL_RE.match(line)
                if m_pasal:
                    cur_pasal = m_pasal.group(1).strip()
                    continue
                m_md = _MD_HEADING_RE.match(line)
                if m_md:
                    cur_heading = m_md.group(2).strip()

            path_parts = [p for p in (cur_lampiran, cur_bab, cur_bagian, cur_pasal, cur_heading if not (cur_bab or cur_pasal) else None) if p]
            unit_states.append({
                "section_path": " > ".join(path_parts) if path_parts else None,
                "pasal_number": cur_pasal,
                "page": cur_page,
            })

        chunks = []
        SMALL_CHUNK_TARGET = 500  # approx 100 tokens
        WINDOW_TARGET = 2000      # approx 400 tokens

        i = 0
        while i < len(units):
            # 1. Build the small indexed chunk (never split a Markdown table unit)
            small_chunk_text = ""
            small_chunk_units = 0
            while i + small_chunk_units < len(units):
                candidate = units[i + small_chunk_units]
                is_table = candidate.startswith("|") and "\n|" in candidate
                if small_chunk_units > 0 and len(small_chunk_text) >= SMALL_CHUNK_TARGET:
                    break
                if small_chunk_units > 0 and is_table and len(small_chunk_text) + len(candidate) > WINDOW_TARGET:
                    break
                small_chunk_text += candidate + ("\n" if is_table else " ")
                small_chunk_units += 1
                if is_table and len(small_chunk_text) >= SMALL_CHUNK_TARGET:
                    break

            if not small_chunk_text.strip():
                i += 1
                continue

            # 2. Build the surrounding window context
            window_text = small_chunk_text
            left_idx = i - 1
            right_idx = i + small_chunk_units

            while len(window_text) < WINDOW_TARGET and (left_idx >= 0 or right_idx < len(units)):
                if left_idx >= 0:
                    window_text = units[left_idx] + " " + window_text
                    left_idx -= 1
                if len(window_text) >= WINDOW_TARGET:
                    break
                if right_idx < len(units):
                    window_text = window_text + " " + units[right_idx]
                    right_idx += 1

            # 3. Apply Contextual Enrichment
            enriched_indexed_text = small_chunk_text.strip()
            if document_summary:
                enriched_indexed_text = f"RINGKASAN DOKUMEN: {document_summary}\n\nPOTONGAN TEKS: {enriched_indexed_text}"

            # 4. Save the chunk with structural metadata
            meta = doc_metadata.copy() if doc_metadata else {}
            meta["window_context"] = window_text.strip()

            span_states = unit_states[i: i + small_chunk_units]
            sec_paths = [s["section_path"] for s in span_states if s["section_path"]]
            pasals = [s["pasal_number"] for s in span_states if s["pasal_number"]]
            pages = [s["page"] for s in span_states if s["page"] is not None]

            if sec_paths and not meta.get("section_path"):
                meta["section_path"] = sec_paths[-1]
            if pasals and not meta.get("pasal_number"):
                meta["pasal_number"] = pasals[-1]
            if pages:
                meta.setdefault("page_start", min(pages))
                meta.setdefault("page_end", max(pages))

            chunks.append({
                "text": enriched_indexed_text,
                "metadata": meta
            })

            i += max(1, small_chunk_units)

        return chunks

    def _clean_chunk(self, chunk_text, metadata):
        # Kept for backward compatibility if needed, though unused in new flow
        clean_text = re.sub(r'\s+', ' ', chunk_text).strip()
        return {"text": clean_text, "metadata": metadata or {}}
