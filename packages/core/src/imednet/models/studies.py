"""Study metadata models for iMedNet."""

from __future__ import annotations

from imednet.models.base import ImednetBaseModel
from imednet.models.engine import ModelEngine


@ModelEngine.register
class Study(ImednetBaseModel):
    """Represents a clinical study and its metadata."""


__all__ = ["Study"]
