"""Interval (visit definition) models for iMedNet."""

from __future__ import annotations

from pydantic import Field

from imednet.models.base import ImednetBaseModel
from imednet.models.engine import ModelEngine


@ModelEngine.register
class FormSummary(ImednetBaseModel):
    """Minimal form details embedded within an interval definition."""

    form_id: int | None = Field(default=None, alias="formId")
    form_key: str | None = Field(default=None, alias="formKey")
    form_name: str | None = Field(default=None, alias="formName")


@ModelEngine.register
class Interval(ImednetBaseModel):
    """Represents a visit interval or event within the study timeline."""

    forms: list[FormSummary] | None = Field(default=None, alias="forms")


__all__ = ["FormSummary", "Interval"]
