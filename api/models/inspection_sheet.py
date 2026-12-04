"""Pydantic schemas for Lembar Pemeriksaan (Inspection Sheet) generation and export."""
from __future__ import annotations

from typing import Literal, Optional
from pydantic import BaseModel, Field


class InspectionSheetRow(BaseModel):
    clause_ref: str
    risk_rating: Literal["High", "Medium"] = "Medium"
    summary_perjanjian: str
    catatan_legal: str


class InspectionSheetPayload(BaseModel):
    perihal: str
    para_pihak: str
    nomor: str
    tanggal: str
    pemohon: str
    keterangan: str
    signature_status: str = ""
    signature_detail: str = ""
    rows: list[InspectionSheetRow] = Field(default_factory=list)


class PrepareInspectionSheetRequest(BaseModel):
    force_regenerate: bool = False


class ExportInspectionSheetRequest(BaseModel):
    format: Literal["docx", "pdf"] = "docx"
    nomor: Optional[str] = None
    pemohon: Optional[str] = None
