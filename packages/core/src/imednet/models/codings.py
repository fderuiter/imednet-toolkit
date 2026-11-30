"""Medical coding models for iMedNet."""

from __future__ import annotations

from imednet.models.base import ImednetBaseModel
from imednet.models.engine import ModelEngine


@ModelEngine.register
class Coding(ImednetBaseModel):
    """Represents a medical coding entry associated with a record."""


__all__ = ["Coding"]
