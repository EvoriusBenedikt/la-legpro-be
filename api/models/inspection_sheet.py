"""Pydantic schemas for Lembar Pemeriksaan (Inspection Sheet) generation and export."""
from __future__ import annotations

from typing import Literal, Optional
from pydantic import BaseModel, Field

RiskLevel = Literal["Tinggi", "Menengah", "Rendah"]

DEFAULT_PEMOHON_PLACEHOLDER = "[Perlu Diisi: Divisi/Unit Pemohon]"
DEFAULT_APPROVAL_STATUS = (
    "Draf perjanjian memerlukan review dan konfirmasi substansi dari Divisi Pemohon "
    "sebelum proses penandatanganan."
)
DEFAULT_KONFIRMASI_USER = (
    "Mohon konfirmasi Divisi Pemohon terkait kesesuaian ruang lingkup komersial, "
    "teknis, dan operasional dalam draf perjanjian ini."
)


class InspectionSheetParty(BaseModel):
    nama_resmi: str
    alias: list[str] = Field(default_factory=list)
    peran: str = ""


class InspectionSheetMetadata(BaseModel):
    perihal: str = ""
    para_pihak: list[InspectionSheetParty] = Field(default_factory=list)
    nomor: Optional[str] = None
    tanggal: Optional[str] = None
    pemohon_divisi: str = DEFAULT_PEMOHON_PLACEHOLDER
    status_persetujuan_user: str = DEFAULT_APPROVAL_STATUS
    status_tanda_tangan: str = ""
    keterangan_ringkasan: list[str] = Field(default_factory=list)


class SummaryPerjanjianItem(BaseModel):
    id: int
    referensi: str
    topik: str
    ringkasan_substantif: str


class CatatanLegalItem(BaseModel):
    id: int
    referensi: str
    related_summary_id: Optional[int] = None
    risk_level: RiskLevel = "Menengah"
    dasar_hukum: str = ""
    celah_atau_risiko: str
    rekomendasi_konkret: str


class StructuredInspectionSheetLLMOutput(BaseModel):
    metadata: InspectionSheetMetadata = Field(default_factory=InspectionSheetMetadata)
    konfirmasi_user: str = DEFAULT_KONFIRMASI_USER
    summary_perjanjian: list[SummaryPerjanjianItem] = Field(default_factory=list)
    catatan_legal: list[CatatanLegalItem] = Field(default_factory=list)


class ApprovalEntry(BaseModel):
    kepada: str = ""
    tanggal: str = ""
    paraf: str = ""


class SignoffParty(BaseModel):
    tanggal: str = ""
    paraf: str = ""


class SignoffBlock(BaseModel):
    manager: SignoffParty = Field(default_factory=SignoffParty)
    pembuat: SignoffParty = Field(default_factory=SignoffParty)


class InspectionSheetRow(BaseModel):
    clause_ref: str
    risk_rating: Literal["High", "Medium", "Low", "Tinggi", "Menengah", "Rendah"] = "Medium"
    summary_perjanjian: str
    catatan_legal: str
    notes: list[CatatanLegalItem] = Field(default_factory=list)
    is_missing_clauses_row: bool = False
    keterangan_user: str = ""
    paraf_user: str = ""


class InspectionSheetPayload(BaseModel):
    perihal: str
    para_pihak: str
    nomor: str
    tanggal: str
    pemohon: str
    keterangan: str
    signature_status: str = ""
    signature_detail: str = ""
    konfirmasi_user: str = ""
    persetujuan: list[ApprovalEntry] = Field(default_factory=lambda: [ApprovalEntry() for _ in range(4)])
    mengetahui: ApprovalEntry = Field(default_factory=ApprovalEntry)
    rows: list[InspectionSheetRow] = Field(default_factory=list)
    catatan_tambahan: str = ""
    signoff: SignoffBlock = Field(default_factory=SignoffBlock)
    is_edited: bool = False
    structured_output: Optional[StructuredInspectionSheetLLMOutput] = None


class SaveInspectionSheetRequest(BaseModel):
    perihal: str
    para_pihak: str
    nomor: str
    tanggal: str
    pemohon: str
    keterangan: str
    konfirmasi_user: str = ""
    persetujuan: list[ApprovalEntry] = Field(default_factory=list)
    mengetahui: ApprovalEntry = Field(default_factory=ApprovalEntry)
    rows: list[InspectionSheetRow] = Field(default_factory=list)
    catatan_tambahan: str = ""
    signoff: SignoffBlock = Field(default_factory=SignoffBlock)


class PrepareInspectionSheetRequest(BaseModel):
    force_regenerate: bool = False


class ExportInspectionSheetRequest(BaseModel):
    format: Literal["docx", "pdf"] = "docx"
    nomor: Optional[str] = None
    pemohon: Optional[str] = None
