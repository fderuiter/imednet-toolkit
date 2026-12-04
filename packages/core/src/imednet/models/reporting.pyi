"""Reporting and analysis models for iMedNet, including CDISC-aligned datasets."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import Field, field_validator, model_validator

from imednet.models.base import ImednetBaseModel

class AdverseEvent(ImednetBaseModel):
    """Canonical CDISC-aligned Adverse Event (AE) reporting model."""

    subject_key: str = Field(..., alias="subjectKey", description="Unique subject identifier")
    ae_term: str = Field(
        ..., alias="aeTerm", description="Reported term for the adverse event (AETERM)"
    )
    ae_decod: str | None = Field(
        None, alias="aeDecod", description="Dictionary-derived preferred term (AEDECOD)"
    )
    ae_severity: str = Field(
        ..., alias="aeSeverity", description="Severity/intensity: MILD, MODERATE, SEVERE (AESEV)"
    )
    ae_serious: bool = Field(
        False, alias="aeSerious", description="Serious Adverse Event flag (AESER)"
    )
    ae_start_date: datetime | None = Field(
        None, alias="aeStartDate", description="Start date/time of event (AESTDTC)"
    )
    ae_end_date: datetime | None = Field(
        None, alias="aeEndDate", description="End date/time of event (AEENDTC)"
    )
    ae_outcome: str | None = Field(
        None, alias="aeOutcome", description="Outcome of adverse event (AEOUT)"
    )
    ae_relationship: str | None = Field(
        None,
        alias="aeRelationship",
        description="Causality / relationship to study drug/device (AEREL)",
    )
    ae_action_taken: str | None = Field(
        None, alias="aeActionTaken", description="Action taken with study drug/device (AEACN)"
    )

    def __init__(
        self,
        *,
        subject_key: str = ...,
        subjectKey: str = ...,
        ae_term: str = ...,
        aeTerm: str = ...,
        ae_decod: str | None = None,
        aeDecod: str | None = None,
        ae_severity: str = ...,
        aeSeverity: str = ...,
        ae_serious: bool = False,
        aeSerious: bool = False,
        ae_start_date: datetime | None = None,
        aeStartDate: datetime | None = None,
        ae_end_date: datetime | None = None,
        aeEndDate: datetime | None = None,
        ae_outcome: str | None = None,
        aeOutcome: str | None = None,
        ae_relationship: str | None = None,
        aeRelationship: str | None = None,
        ae_action_taken: str | None = None,
        aeActionTaken: str | None = None,
    ) -> None: ...

class ProtocolDeviation(ImednetBaseModel):
    """Canonical CDISC-aligned Protocol Deviation (PD) reporting model."""

    subject_key: str = Field(..., alias="subjectKey", description="Unique subject identifier")
    dv_term: str = Field(..., alias="dvTerm", description="Description of the deviation (DVTERM)")
    dv_category: str = Field(
        ...,
        alias="dvCategory",
        description="Deviation category, e.g., ELIGIBILITY, CONSENT, PROCEDURE (DVCAT)",
    )
    dv_severity: str = Field(
        ..., alias="dvSeverity", description="Deviation classification: MAJOR, MINOR, CRITICAL"
    )
    dv_date: datetime = Field(..., alias="dvDate", description="Date/time of deviation (DVSTDTC)")
    dv_status: str = Field(
        "Unreviewed", alias="dvStatus", description="Triage status: Unreviewed, Approved, Escalated"
    )

    def __init__(
        self,
        *,
        subject_key: str = ...,
        subjectKey: str = ...,
        dv_term: str = ...,
        dvTerm: str = ...,
        dv_category: str = ...,
        dvCategory: str = ...,
        dv_severity: str = ...,
        dvSeverity: str = ...,
        dv_date: datetime = ...,
        dvDate: datetime = ...,
        dv_status: str = "Unreviewed",
        dvStatus: str = "Unreviewed",
    ) -> None: ...

class DeviceDeficiency(ImednetBaseModel):
    """Canonical CDISC-aligned Device Deficiency (DE; legacy DD) reporting model."""

    subject_key: str = Field(..., alias="subjectKey", description="Unique subject identifier")
    dd_term: str = Field(..., alias="ddTerm", description="Deficiency term (DETERM; legacy DDTERM)")
    dd_category: str = Field(
        ..., alias="ddCategory", description="Category of deficiency (DECAT; legacy DDCAT)"
    )
    dd_serious: bool = Field(
        False,
        alias="ddSerious",
        description="Serious Adverse Event relation flag (DESER; legacy DDSER)",
    )
    dd_date: datetime = Field(
        ...,
        alias="ddDate",
        description="Date/time of deficiency occurrence (DESTDTC; legacy DDSTDTC)",
    )

    def __init__(
        self,
        *,
        subject_key: str = ...,
        subjectKey: str = ...,
        dd_term: str = ...,
        ddTerm: str = ...,
        dd_category: str = ...,
        ddCategory: str = ...,
        dd_serious: bool = False,
        ddSerious: bool = False,
        dd_date: datetime = ...,
        ddDate: datetime = ...,
    ) -> None: ...
    @model_validator(mode="before")
    @classmethod
    def _coerce_de_aliases(cls, values: Any) -> Any: ...
    @property
    def de_term(self) -> str: ...
    @property
    def de_category(self) -> str: ...
    @property
    def de_serious(self) -> bool: ...
    @property
    def de_date(self) -> datetime: ...

class SubjectLevelAnalysis(ImednetBaseModel):
    """Subject-Level Analysis Dataset (ADSL)."""

    subject_key: str = Field(..., alias="subjectKey")

    def __init__(
        self, *, subject_key: str = ..., subjectKey: str = ..., **extra_data: Any
    ) -> None: ...

class AnalysisAdverseEvent(ImednetBaseModel):
    """Analysis Adverse Event Dataset (ADAE)."""

    subject_key: str = Field(..., alias="subjectKey")

    def __init__(
        self, *, subject_key: str = ..., subjectKey: str = ..., **extra_data: Any
    ) -> None: ...

class AnalysisLabResult(ImednetBaseModel):
    """Analysis Lab Result Dataset (ADLB)."""

    subject_key: str = Field(..., alias="subjectKey")

    def __init__(
        self, *, subject_key: str = ..., subjectKey: str = ..., **extra_data: Any
    ) -> None: ...

class Demographics(ImednetBaseModel):
    """Canonical CDISC-aligned Demographics (DM) reporting model."""

    subject_key: str = Field(..., alias="subjectKey", description="Unique subject identifier")
    sex: str = Field(..., alias="sex", description="Biological sex of the subject (SEX)")
    birth_date: datetime | None = Field(
        None, alias="birthDate", description="Date of birth of the subject (BRTHDTC)"
    )
    age: int | None = Field(None, alias="age", description="Age in years of the subject (AGE)")
    race: str | None = Field(None, alias="race", description="Reported race of the subject (RACE)")
    ethnicity: str | None = Field(
        None, alias="ethnicity", description="Ethnicity of the subject (ETHNIC)"
    )

    def __init__(
        self,
        *,
        subject_key: str = ...,
        subjectKey: str = ...,
        sex: str,
        birth_date: datetime | None = None,
        birthDate: datetime | None = None,
        age: int | None = None,
        race: str | None = None,
        ethnicity: str | None = None,
    ) -> None: ...

class VitalSigns(ImednetBaseModel):
    """Canonical CDISC-aligned Vital Signs (VS) reporting model."""

    subject_key: str = Field(..., alias="subjectKey", description="Unique subject identifier")
    vs_test: str = Field(..., alias="vsTest", description="Vital signs test name (VSTEST)")
    vs_test_cd: str | None = Field(
        None, alias="vsTestCd", description="Vital signs test short code (VSTESTCD)"
    )
    vs_result: float | str = Field(
        ..., alias="vsResult", description="Vital signs measurement result (VSORRES/VSSTRESN)"
    )
    vs_unit: str | None = Field(
        None, alias="vsUnit", description="Vital signs measurement unit (VSORRESU/VSSTRESU)"
    )
    vs_date: datetime = Field(
        ..., alias="vsDate", description="Date/time of vital signs measurement (VSDTC)"
    )

    def __init__(
        self,
        *,
        subject_key: str = ...,
        subjectKey: str = ...,
        vs_test: str = ...,
        vsTest: str = ...,
        vs_test_cd: str | None = None,
        vsTestCd: str | None = None,
        vs_result: float | str = ...,
        vsResult: float | str = ...,
        vs_unit: str | None = None,
        vsUnit: str | None = None,
        vs_date: datetime = ...,
        vsDate: datetime = ...,
    ) -> None: ...
    @field_validator("vs_result", mode="before")
    @classmethod
    def _coerce_result(cls, v: Any) -> Any: ...

VitalSign = VitalSigns

__all__ = [
    "AdverseEvent",
    "AnalysisAdverseEvent",
    "AnalysisLabResult",
    "Demographics",
    "DeviceDeficiency",
    "ProtocolDeviation",
    "SubjectLevelAnalysis",
    "VitalSign",
    "VitalSigns",
]
