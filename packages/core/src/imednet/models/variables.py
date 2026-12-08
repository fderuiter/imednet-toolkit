"""Models for form variables (data fields) in iMedNet."""

from __future__ import annotations

from pydantic import Field

from imednet.models.base import ImednetBaseModel
from imednet.models.engine import ModelEngine


@ModelEngine.register
class Variable(ImednetBaseModel):
    """Definition of a data field (question) on a form."""

    label: str | None = Field(default=None, alias="label")
    variable_oid: str | None = Field(default=None, alias="variableOid")
    required: bool | str | None = Field(
        default=None, alias="required", json_schema_extra={"sdk_only": True}
    )


__all__ = ["Variable"]
