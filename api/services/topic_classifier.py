"""Question topic classification (keyword fast-path + LLM fallback).

Classifies user questions into one primary topic and up to 3 secondary topics
with relevance percentages, backed by the `qa_topics` table (seeded with
canonical topics and cached in memory).
"""
from __future__ import annotations

import re
import time
from typing import Any

from services import pg_service

DEFAULT_TOPICS: list[dict[str, Any]] = [
    {
        "slug": "kredit",
        "name": "Kredit",
        "description": "Pembiayaan, kredit, agunan, kolektibilitas, restrukturisasi, dan risiko kredit.",
        "keywords": ["kredit", "pinjaman", "debitur", "agunan", "jaminan", "kolektibilitas", "restrukturisasi", "plafon", "bunga", "pembiayaan", "kpr", "kur", "npl", "slik", "credit", "loan", "collateral"],
        "retrieval_boost_terms": ["kredit", "pembiayaan", "perbankan", "keuangan"],
        "color_tone": "blue",
    },
    {
        "slug": "apu_ppt",
        "name": "APU-PPT",
        "description": "Anti Pencucian Uang, Pencegahan Pendanaan Terorisme, CDD/EDD, KYC, dan pelaporan PPATK.",
        "keywords": ["apu", "ppt", "apu-ppt", "pencucian uang", "terorisme", "ppatk", "kyc", "cdd", "edd", "beneficial owner", "pemilik manfaat", "transaksi mencurigakan", "ltkm", "ltkt", "aml", "cft", "sanction", "pep"],
        "retrieval_boost_terms": ["apu-ppt", "pencucian uang", "ppatk", "kepatuhan"],
        "color_tone": "rose",
    },
    {
        "slug": "sdm",
        "name": "SDM",
        "description": "Ketenagakerjaan, kepegawaian, PKWT/PKWTT, PHK, kompensasi, dan kode etik karyawan.",
        "keywords": ["sdm", "karyawan", "pegawai", "ketenagakerjaan", "pkwt", "pkwtt", "phk", "upah", "gaji", "cuti", "pesangon", "outsourcing", "alih daya", "disiplin", "kode etik", "hr", "employment", "labor"],
        "retrieval_boost_terms": ["sdm", "ketenagakerjaan", "internal"],
        "color_tone": "emerald",
    },
    {
        "slug": "operasional",
        "name": "Operasional",
        "description": "SOP operasional, layanan nasabah, proses bisnis harian, BCM, dan risiko operasional.",
        "keywords": ["operasional", "sop", "prosedur", "layanan", "nasabah", "cabang", "transaksi harian", "bcm", "business continuity", "insiden operasional", "sla", "fraud operasional", "operational"],
        "retrieval_boost_terms": ["operasional", "internal", "sop"],
        "color_tone": "amber",
    },
    {
        "slug": "ti_keamanan",
        "name": "TI & Keamanan Siber",
        "description": "Teknologi informasi, keamanan siber, perlindungan data pribadi (UU PDP), cloud, dan insiden siber.",
        "keywords": ["ti", "it", "siber", "cyber", "keamanan informasi", "data pribadi", "uu pdp", "pdp", "cloud", "server", "kebocoran data", "enkripsi", "akses sistem", "iso 27001", "disaster recovery", "drc", "privacy"],
        "retrieval_boost_terms": ["teknologi", "siber", "data pribadi", "ti"],
        "color_tone": "indigo",
    },
    {
        "slug": "kontrak_pengadaan",
        "name": "Kontrak & Pengadaan",
        "description": "Perjanjian, PKS, NDA, vendor, pengadaan barang/jasa, wanprestasi, dan ganti rugi.",
        "keywords": ["kontrak", "perjanjian", "pks", "nda", "mou", "vendor", "pengadaan", "procurement", "wanprestasi", "force majeure", "ganti rugi", "klausul", "terminasi", "adendum", "contract", "agreement"],
        "retrieval_boost_terms": ["kontrak", "pengadaan", "perjanjian", "komersial"],
        "color_tone": "blue",
    },
    {
        "slug": "kepatuhan_tata_kelola",
        "name": "Kepatuhan & Tata Kelola",
        "description": "GCG, kepatuhan regulasi OJK/BI, audit internal, pelaporan regulator, dan manajemen risiko umum.",
        "keywords": ["kepatuhan", "compliance", "gcg", "tata kelola", "ojk", "bank indonesia", "audit", "regulator", "sanksi administratif", "manajemen risiko", "direksi", "komisaris", "rups", "governance"],
        "retrieval_boost_terms": ["kepatuhan", "tata kelola", "ojk", "regulasi"],
        "color_tone": "indigo",
    },
    {
        "slug": "umum",
        "name": "Umum",
        "description": "Pertanyaan hukum atau informasi umum yang tidak spesifik ke satu domain.",
        "keywords": [],
        "retrieval_boost_terms": [],
        "color_tone": "slate",
    },
]

_CACHE_TTL_SECS = 300.0
_topics_cache: list[dict[str, Any]] | None = None
_topics_cache_ts: float = 0.0


def get_active_topics() -> list[dict[str, Any]]:
    """Load active topics from `qa_topics` (with 5-min in-memory cache + seed fallback)."""
    global _topics_cache, _topics_cache_ts
    now = time.monotonic()
    if _topics_cache is not None and (now - _topics_cache_ts) < _CACHE_TTL_SECS:
        return _topics_cache

    try:
        rows = pg_service.query(
            "SELECT slug, name, description, keywords, retrieval_boost_terms, color_tone "
            "FROM qa_topics WHERE is_active = TRUE ORDER BY id ASC"
        )
        if rows:
            _topics_cache = rows
            _topics_cache_ts = now
            return rows
    except Exception:
        pass

    _topics_cache = DEFAULT_TOPICS
    _topics_cache_ts = now
    return DEFAULT_TOPICS


def _keyword_score(question: str, topics: list[dict[str, Any]]) -> list[tuple[dict[str, Any], float]]:
    text = (question or "").lower()
    scored: list[tuple[dict[str, Any], float]] = []
    for topic in topics:
        kws = topic.get("keywords") or []
        if not kws:
            continue
        score = 0.0
        for kw in kws:
            k = str(kw).strip().lower()
            if not k:
                continue
            # Multi-word phrases match as substring; short tokens use word boundaries.
            if " " in k or "-" in k:
                if k in text:
                    score += 2.0
            else:
                if re.search(rf"\b{re.escape(k)}\b", text):
                    score += 1.0 if len(k) <= 3 else 1.5
        if score > 0:
            scored.append((topic, score))
    scored.sort(key=lambda pair: pair[1], reverse=True)
    return scored


def _llm_classify(question: str, topics: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Fast low-token LLM fallback when keyword matching is ambiguous or empty."""
    try:
        from services.llm_client import call_llm, extract_json
    except Exception:
        return None

    topic_lines = "\n".join(
        f"- {t['name']}: {t.get('description', '')}" for t in topics
    )
    prompt = (
        "Klasifikasikan pertanyaan pengguna berikut ke dalam SATU topik utama (primary_topic) "
        "dan maksimal 3 topik sekunder (secondary_topics) beserta persentase relevansinya (1-99).\n"
        f"Daftar topik yang valid:\n{topic_lines}\n\n"
        f"Pertanyaan: {(question or '')[:600]}\n\n"
        "Kembalikan HANYA JSON valid tanpa markdown:\n"
        '{"primary_topic": "<nama topik dari daftar>", '
        '"secondary_topics": [{"topic": "<nama topik>", "relevance_pct": 65}]}'
    )
    try:
        raw = call_llm(
            [{"role": "user", "content": prompt}],
            temperature=0.0,
            timeout=5,
            max_attempts=1,
            max_tokens=180,
        )
        parsed = extract_json(raw)
        if not isinstance(parsed, dict):
            return None
        valid_by_lower = {t["name"].lower(): t for t in topics}
        prim_raw = str(parsed.get("primary_topic") or "").strip().lower()
        prim_topic = valid_by_lower.get(prim_raw)
        if not prim_topic:
            return None

        sec_out: list[dict[str, Any]] = []
        seen = {prim_topic["name"].lower()}
        for item in (parsed.get("secondary_topics") or []):
            if not isinstance(item, dict):
                continue
            t_raw = str(item.get("topic") or "").strip().lower()
            t_obj = valid_by_lower.get(t_raw)
            if not t_obj or t_obj["name"].lower() in seen:
                continue
            try:
                pct = max(1, min(99, int(round(float(item.get("relevance_pct", 0))))))
            except Exception:
                pct = 30
            seen.add(t_obj["name"].lower())
            sec_out.append({"topic": t_obj["name"], "relevance_pct": pct})
            if len(sec_out) >= 3:
                break

        return {
            "primary_topic": prim_topic["name"],
            "secondary_topics": sec_out,
            "topic_source": "llm",
            "boost_terms": list(prim_topic.get("retrieval_boost_terms") or []),
            "color_tone": prim_topic.get("color_tone") or "indigo",
        }
    except Exception:
        return None


def classify_question_topic(question: str) -> dict[str, Any]:
    """Classify a question into primary_topic + secondary_topics with relevance %.

    1. Fast keyword/rule check first (zero network latency).
    2. LLM fallback only if no keywords match or top-2 are tied.
    3. Safe fallback to 'Umum' on timeout/failure.
    """
    topics = get_active_topics()
    scored = _keyword_score(question, topics)

    # Clear keyword winner: at least 1 match, and either only 1 candidate or clear margin
    if scored and (len(scored) == 1 or scored[0][1] > scored[1][1]):
        top_topic, top_score = scored[0]
        secondary: list[dict[str, Any]] = []
        for sec_topic, sec_score in scored[1:4]:
            pct = max(10, min(95, int(round((sec_score / top_score) * 100))))
            secondary.append({"topic": sec_topic["name"], "relevance_pct": pct})
        boost_terms = list(top_topic.get("retrieval_boost_terms") or [])
        for sec_topic, _ in scored[1:2]:
            for bt in (sec_topic.get("retrieval_boost_terms") or [])[:2]:
                if bt not in boost_terms:
                    boost_terms.append(bt)
        return {
            "primary_topic": top_topic["name"],
            "secondary_topics": secondary,
            "topic_source": "keyword",
            "boost_terms": boost_terms,
            "color_tone": top_topic.get("color_tone") or "indigo",
        }

    # Ambiguous or zero keyword hits -> fast LLM fallback
    llm_res = _llm_classify(question, topics)
    if llm_res:
        return llm_res

    # If keywords tied and LLM failed, still use the first keyword match over 'Umum'
    if scored:
        top_topic, top_score = scored[0]
        secondary = [
            {
                "topic": sec_topic["name"],
                "relevance_pct": max(10, min(95, int(round((sec_score / top_score) * 100)))),
            }
            for sec_topic, sec_score in scored[1:4]
        ]
        return {
            "primary_topic": top_topic["name"],
            "secondary_topics": secondary,
            "topic_source": "keyword",
            "boost_terms": list(top_topic.get("retrieval_boost_terms") or []),
            "color_tone": top_topic.get("color_tone") or "indigo",
        }

    return {
        "primary_topic": "Umum",
        "secondary_topics": [],
        "topic_source": "fallback",
        "boost_terms": [],
        "color_tone": "slate",
    }
