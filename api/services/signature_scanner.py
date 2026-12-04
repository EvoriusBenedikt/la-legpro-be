"""Visual signature & stamp scanner for uploaded contracts (PDF and DOCX).

Inspects the trailing signature block / pages of a stored contract file using
PyMuPDF / python-docx and (when candidate pages or embedded images exist)
the configured Vision LLM to determine whether the contract is signed,
partially signed, or unsigned.
"""
from __future__ import annotations

import base64
import io
import os
import re
import zipfile
from dataclasses import dataclass
from typing import Any

from services.llm_client import call_llm, extract_json

_SIG_PAGE_HINT_RE = re.compile(
    r"(tanda\s*tangan|demikian\s+perjanjian|pihak\s+pertama|pihak\s+kedua|"
    r"menyetujui|mengetahui|ditandatangani|materai|meterai|authorized\s+signature)",
    re.IGNORECASE,
)

_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")


@dataclass
class SignatureScanResult:
    status: str  # Tertandatangani Lengkap | Tertandatangani Sebagian | Belum Ditandatangani | Tidak Terdeteksi
    detail: str
    has_stamp_or_materai: bool = False


def _resolve_stored_file(doc_id: str, filename: str) -> str | None:
    if not doc_id or not filename:
        return None
    try:
        from history import _contract_file_path
        path = _contract_file_path(doc_id, filename)
        if path and os.path.exists(path):
            return path
    except Exception:
        pass
    return None


def _scan_images_with_vlm(images_b64: list[str], context_hint: str = "") -> SignatureScanResult | None:
    if not images_b64:
        return None

    content: list[dict[str, Any]] = [
        {
            "type": "text",
            "text": (
                "Periksa gambar halaman/blok tanda tangan kontrak berikut.\n"
                "Tentukan apakah terdapat tanda tangan basah/elektronik, paraf, atau materai/stempel perusahaan "
                "pada setiap slot penandatangan.\n"
                f"{('Konteks teks blok penandatangan:\n' + context_hint[:1200] + '\n') if context_hint else ''}"
                "Keluarkan HANYA JSON valid dengan format:\n"
                "{\n"
                '  "status": "Tertandatangani Lengkap" | "Tertandatangani Sebagian" | "Belum Ditandatangani",\n'
                '  "signed_parties": ["nama/pihak yang sudah bertanda tangan"],\n'
                '  "unsigned_parties": ["nama/pihak yang masih kosong"],\n'
                '  "has_stamp_or_materai": true | false,\n'
                '  "summary": "Ringkasan singkat 1 kalimat dalam Bahasa Indonesia"\n'
                "}"
            ),
        }
    ]
    for b64 in images_b64[:2]:
        content.append({"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}})

    try:
        raw = call_llm(
            [{"role": "user", "content": content}],
            temperature=0.0,
            timeout=25,
            max_attempts=2,
            thinking=False,
        )
        parsed = extract_json(raw)
        if isinstance(parsed, dict) and parsed.get("status"):
            status = str(parsed.get("status") or "Tidak Terdeteksi").strip()
            if status not in {
                "Tertandatangani Lengkap",
                "Tertandatangani Sebagian",
                "Belum Ditandatangani",
            }:
                status = "Tidak Terdeteksi"
            summary = str(parsed.get("summary") or "").strip()
            has_stamp = bool(parsed.get("has_stamp_or_materai"))
            if not summary:
                signed = parsed.get("signed_parties") or []
                unsigned = parsed.get("unsigned_parties") or []
                parts = []
                if signed:
                    parts.append(f"Sudah ditandatangani oleh {', '.join(map(str, signed))}")
                if unsigned:
                    parts.append(f"belum ditandatangani oleh {', '.join(map(str, unsigned))}")
                summary = "; ".join(parts) or status
            if has_stamp and "materai" not in summary.lower() and "stempel" not in summary.lower():
                summary = f"{summary} (terdeteksi stempel/materai)"
            return SignatureScanResult(status=status, detail=summary, has_stamp_or_materai=has_stamp)
    except Exception as exc:
        print(f"[SignatureScanner] VLM scan failed: {exc}")
    return None


def _scan_pdf(path: str) -> SignatureScanResult:
    import fitz

    doc = fitz.open(path)
    try:
        total = len(doc)
        if total == 0:
            return SignatureScanResult("Tidak Terdeteksi", "Dokumen PDF kosong.")

        candidate_indices: list[int] = []
        for idx in range(max(0, total - 4), total):
            txt = doc[idx].get_text("text") or ""
            if _SIG_PAGE_HINT_RE.search(txt):
                candidate_indices.append(idx)

        if not candidate_indices:
            candidate_indices = [total - 1]
        # Keep up to the last 2 candidate pages
        candidate_indices = candidate_indices[-2:]

        images_b64: list[str] = []
        snippets: list[str] = []
        for idx in candidate_indices:
            page = doc[idx]
            snippets.append((page.get_text("text") or "").strip()[-800:])
            pix = page.get_pixmap(dpi=150)
            images_b64.append(base64.b64encode(pix.tobytes("png")).decode("ascii"))

        vlm_res = _scan_images_with_vlm(images_b64, context_hint="\n---\n".join(snippets))
        if vlm_res:
            return vlm_res
        return SignatureScanResult("Tidak Terdeteksi", "Pemindaian visual tanda tangan tidak tersedia saat ini.")
    finally:
        doc.close()


def _scan_docx(path: str) -> SignatureScanResult:
    import docx

    doc = docx.Document(path)
    tail_lines: list[str] = []
    for p in doc.paragraphs[-25:]:
        t = (p.text or "").strip()
        if t:
            tail_lines.append(t)
    for tbl in doc.tables[-2:]:
        for row in tbl.rows:
            cells = [c.text.strip() for c in row.cells if c.text.strip()]
            if cells:
                tail_lines.append(" | ".join(cells))
    tail_text = "\n".join(tail_lines)

    # Check for embedded images in the trailing tables / document media
    sig_images_b64: list[str] = []
    try:
        with zipfile.ZipFile(path, "r") as zf:
            media_names = [
                n for n in zf.namelist()
                if n.startswith("word/media/") and n.lower().endswith(_IMAGE_EXTS)
            ]
            # If there are multiple media files (e.g. header logo + signature), inspect the last 2
            # because signature images are typically added at the end of the document.
            for name in media_names[-2:]:
                raw_bytes = zf.read(name)
                if len(raw_bytes) < 512:
                    continue
                if name.lower().endswith(".png"):
                    sig_images_b64.append(base64.b64encode(raw_bytes).decode("ascii"))
                else:
                    try:
                        from PIL import Image
                        im = Image.open(io.BytesIO(raw_bytes)).convert("RGBA")
                        out = io.BytesIO()
                        im.save(out, format="PNG")
                        sig_images_b64.append(base64.b64encode(out.getvalue()).decode("ascii"))
                    except Exception:
                        sig_images_b64.append(base64.b64encode(raw_bytes).decode("ascii"))
    except Exception as exc:
        print(f"[SignatureScanner] DOCX media read error: {exc}")

    if sig_images_b64:
        vlm_res = _scan_images_with_vlm(sig_images_b64, context_hint=tail_text)
        if vlm_res:
            return vlm_res

    if _SIG_PAGE_HINT_RE.search(tail_text):
        return SignatureScanResult(
            status="Belum Ditandatangani",
            detail="Blok penandatangan ditemukan pada naskah DOCX, namun belum terdapat gambar tanda tangan/stempel.",
        )
    return SignatureScanResult(
        status="Tidak Terdeteksi",
        detail="Tidak ditemukan blok atau gambar tanda tangan pada bagian akhir dokumen DOCX.",
    )


def scan_document_signatures(doc_id: str, filename: str) -> SignatureScanResult:
    """Scan the stored contract file (PDF or DOCX) for visual signatures/stamps."""
    path = _resolve_stored_file(doc_id, filename)
    if not path:
        return SignatureScanResult(
            status="Tidak Terdeteksi",
            detail="Berkas sumber dokumen belum tersimpan untuk pemindaian tanda tangan.",
        )

    ext = os.path.splitext(path)[1].lower()
    try:
        if ext == ".pdf":
            return _scan_pdf(path)
        if ext == ".docx":
            return _scan_docx(path)
    except Exception as exc:
        print(f"[SignatureScanner] Unexpected error scanning {filename}: {exc}")

    return SignatureScanResult(
        status="Tidak Terdeteksi",
        detail=f"Format berkas ({ext or 'tidak diketahui'}) belum mendukung pemindaian tanda tangan.",
    )
