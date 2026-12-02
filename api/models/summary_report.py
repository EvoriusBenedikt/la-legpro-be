"""Canonical Pydantic schema for the 7-section Contract Summary Report."""
from __future__ import annotations

from typing import Literal, Optional
from pydantic import BaseModel, Field


class ActiveReferenceItem(BaseModel):
    title: str
    source_type: str = "regulation"  # regulation | internal | url
    legal_status: Optional[str] = None
    fetched_at: Optional[str] = None
    portal_label: Optional[str] = None


class DocumentOverview(BaseModel):
    document_title: str
    document_type: str = "Not specified in draft"
    execution_date: str = "Not specified in draft"
    expiration_renewal_date: str = "Not specified in draft"
    governing_law_jurisdiction: str = "Not specified in draft"
    engine_version: str = "Legal Analyzer v2"
    generated_at: str = ""
    active_references: list[ActiveReferenceItem] = Field(default_factory=list)


class PartySummary(BaseModel):
    party_name: str
    role: str = "Party"
    primary_rights: list[str] = Field(default_factory=list)
    core_obligations: list[str] = Field(default_factory=list)
    signatory_name: str = "Not specified in draft"
    signatory_title: str = "Not specified in draft"
    signature_status: Literal["signed", "blank_in_draft", "not_specified"] = "not_specified"


class ClauseMatrixRow(BaseModel):
    clause_ref: str
    page_ref: str = "—"
    title_category: str = ""
    summary: str = ""
    risk_rating: Literal["Low", "Medium", "High"] = "Low"
    citations: list[str] = Field(default_factory=list)
    recommendation: str = ""


class RiskGroupItem(BaseModel):
    clause_ref: str
    title: str = ""
    risk_rating: Literal["Low", "Medium", "High"] = "Medium"
    summary: str = ""
    citations: list[str] = Field(default_factory=list)
    recommendation: str = ""


class MissingClauseItem(BaseModel):
    clause_name: str
    importance: str = "Medium"
    reason: str = ""
    suggested_text: str = ""


class RiskSummary(BaseModel):
    high_risk: list[RiskGroupItem] = Field(default_factory=list)
    medium_risk: list[RiskGroupItem] = Field(default_factory=list)
    low_risk: list[RiskGroupItem] = Field(default_factory=list)
    missing_mandatory_clauses: list[MissingClauseItem] = Field(default_factory=list)


class DeadlineMilestone(BaseModel):
    date_or_trigger: str
    event_deadline: str
    responsible_party: str = "Not specified in draft"
    required_action: str = ""
    source_ref: str = "—"


class NextSteps(BaseModel):
    immediate_revisions: list[str] = Field(default_factory=list)
    internal_verification: list[str] = Field(default_factory=list)
    signoff_checklist: list[str] = Field(default_factory=list)


class SummaryReportPayload(BaseModel):
    overview: DocumentOverview
    parties: list[PartySummary] = Field(default_factory=list)
    executive_summary: str = ""
    clause_matrix: list[ClauseMatrixRow] = Field(default_factory=list)
    risk_summary: RiskSummary = Field(default_factory=RiskSummary)
    deadlines_milestones: list[DeadlineMilestone] = Field(default_factory=list)
    next_steps: NextSteps = Field(default_factory=NextSteps)


class CreateSummaryReportRequest(BaseModel):
    language: Literal["id", "en"] = "id"
    force_regenerate: bool = False


class RenderSummaryPdfRequest(BaseModel):
    include_sections: list[int] = Field(default_factory=lambda: [1, 2, 3, 4, 5, 6, 7])
    prepared_by: Optional[str] = None
    reviewer_name: Optional[str] = None
