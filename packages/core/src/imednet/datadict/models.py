"""Canonical Pydantic v2 data models for iMednet Data Dictionary."""

# ruff: noqa: N815

from __future__ import annotations

import threading
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_validator

from .normalize import to_camel_case

_DATADICT_CACHE_LOCK = threading.RLock()


def _freeze_signature_value(value: Any) -> Any:
    """Convert nested containers into lightweight structural tuples for cache guards."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        if not value:
            return ()
        return tuple((k, _freeze_signature_value(v)) for k, v in value.items())
    if isinstance(value, list):
        if not value:
            return ()
        return tuple(_freeze_signature_value(item) for item in value)
    if isinstance(value, tuple):
        return tuple(_freeze_signature_value(item) for item in value)
    if isinstance(value, set):
        return frozenset(_freeze_signature_value(item) for item in value)
    return repr(value)


def _rule_signature(rule: BusinessLogicRule) -> tuple[Any, ...]:
    """Return a lightweight structural fingerprint for a BusinessLogicRule."""
    return (
        id(rule),
        rule.id,
        rule.name,
        rule.type,
        rule.status,
        rule.form,
        _freeze_signature_value(rule.logic) if rule.logic is not None else None,
        rule.logicRawXml,
        _freeze_signature_value(rule.extraAttributes) if rule.extraAttributes else None,
    )


def _coerce_optional_bool(val: Any) -> bool | None:
    """Coerce optional boolean or ODM Yes/No tokens into ``bool | None``."""
    if val is None:
        return None
    if isinstance(val, bool):
        return val
    if isinstance(val, int):
        return bool(val)
    if isinstance(val, str):
        cleaned = val.strip().lower()
        if not cleaned:
            return None
        if cleaned in {"yes", "y", "true", "1"}:
            return True
        if cleaned in {"no", "n", "false", "0"}:
            return False
    raise ValueError(f"Invalid boolean value: {val!r}")


class DictCompatMixin:
    """Provides dictionary-like interface for legacy callers."""

    def __getitem__(self, key: str) -> Any:
        """Allow dict-like indexing with header names or attribute names."""
        # 1. Exact attribute
        if hasattr(self, key):
            val = getattr(self, key)
            if not callable(val):
                return val

        # 2. camelCased attribute
        camel = to_camel_case(key)
        if hasattr(self, camel):
            val = getattr(self, camel)
            if not callable(val):
                return val

        # 3. extraAttributes
        extra: dict[str, Any] = getattr(self, "extraAttributes", {})
        if key in extra:
            return extra[key]
        if camel in extra:
            return extra[camel]

        # 4. Case-insensitive lookup in extraAttributes
        for k, v in extra.items():
            if k.lower() == key.lower():
                return v

        raise KeyError(key)

    def get(self, key: str, default: Any = None) -> Any:
        """Return value for key or default if absent."""
        try:
            val = self[key]
            return default if val is None else val
        except KeyError:
            return default

    def __contains__(self, key: str) -> bool:
        """Check if key exists in attributes or extraAttributes."""
        try:
            self[key]
            return True
        except KeyError:
            return False

    def keys(self) -> list[str]:
        """Return list of accessible keys."""
        res: list[str] = []
        if isinstance(self, BaseModel):
            res.extend(type(self).model_fields.keys())
        extra = getattr(self, "extraAttributes", {})
        res.extend(extra.keys())
        # Include dynamic backward-compatibility properties if present on object
        for prop in ("questions", "choices", "business_logic"):
            if hasattr(self, prop) and prop not in res:
                res.append(prop)
        return res

    def items(self) -> list[tuple[str, Any]]:
        """Return list of (key, value) pairs."""
        res: list[tuple[str, Any]] = []
        for k in self.keys():
            res.append((k, self.get(k)))
        return res


class Alias(DictCompatMixin, BaseModel):
    """A CDISC/CDASH/SDTM terminology alias element (``<Alias>``)."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    context: str = Field(default="CDASH", description="Alias context (e.g. CDASH, SDTM, CDISC)")
    name: str = Field(description="Alias target identifier or terminology name")


class Metadata(BaseModel):
    """Metadata envelope for the study data dictionary."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    schemaVersion: str = Field(default="1.0.0", description="Data dictionary schema version")
    studyKey: str | None = Field(default=None, description="Study key")
    generatedAt: str | None = Field(
        default=None, description="Timestamp of data dictionary generation"
    )
    source: str | None = Field(default=None, description="Source of generation (csv, api)")
    validationWarnings: list[str] = Field(
        default_factory=list, description="Warnings generated during loading/validation"
    )
    aliases: list[Alias] = Field(
        default_factory=list, description="Protocol or study-level CDISC aliases"
    )
    extraAttributes: dict[str, Any] = Field(
        default_factory=dict, description="Unknown metadata columns or properties"
    )

    @classmethod
    def create(
        cls,
        study_key: str | None = None,
        source: str | None = None,
        validation_warnings: list[str] | None = None,
        aliases: list[Alias] | None = None,
        **extra: Any,
    ) -> Metadata:
        """Create a Metadata envelope with current UTC timestamp."""
        now_timestamp = datetime.now(UTC).strftime("%m-%d-%Y %H:%M:%S")
        explicit_extra = extra.pop("extraAttributes", None)
        merged_extra: dict[str, Any] = {}
        if isinstance(explicit_extra, dict):
            merged_extra.update(explicit_extra)
        merged_extra.update(extra)
        return cls(
            schemaVersion="1.0.0",
            studyKey=study_key,
            generatedAt=now_timestamp,
            source=source,
            validationWarnings=validation_warnings or [],
            aliases=aliases or [],
            extraAttributes=merged_extra,
        )

    def __eq__(self, other: Any) -> bool:
        """Equality comparison excluding generatedAt for deterministic testing."""
        if not isinstance(other, Metadata):
            return False
        d1 = self.model_dump(exclude={"generatedAt"})
        d2 = other.model_dump(exclude={"generatedAt"})
        return d1 == d2

    def __hash__(self) -> int:
        """Hash method based on object identity."""
        return id(self)


class Choice(DictCompatMixin, BaseModel):
    """A choice option for single-select or multi-select variables."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    choiceText: str = Field(description="Display text of the choice")
    choiceValue: str = Field(description="Coded value of the choice")
    position: int | None = Field(default=None, description="Display order sequence")
    rank: float | None = Field(
        default=None, description="Optional numeric rank on ODM CodeListItem or EnumeratedItem"
    )
    aliases: list[Alias] = Field(
        default_factory=list, description="CDASH/SDTM aliases for this coded item"
    )
    extraAttributes: dict[str, Any] = Field(
        default_factory=dict, description="Unknown columns for this choice"
    )


class CodeList(DictCompatMixin, BaseModel):
    """A CDISC ODM ``<CodeList>`` definition for controlled terminology."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    oid: str = Field(description="Unique OID for the CodeList")
    name: str | None = Field(default=None, description="Human-readable CodeList name")
    dataType: str = Field(default="text", description="ODM DataType of coded values")
    sasFormatName: str | None = Field(default=None, description="SAS format name")
    description: str | None = Field(default=None, description="Optional CodeList description")
    choices: list[Choice] = Field(default_factory=list, description="Coded items in this CodeList")
    externalCodeList: dict[str, str] | None = Field(
        default=None,
        description="External dictionary reference attributes (Dictionary, Version, ref, href)",
    )
    aliases: list[Alias] = Field(
        default_factory=list, description="CDASH/SDTM aliases on this CodeList"
    )
    extraAttributes: dict[str, Any] = Field(
        default_factory=dict, description="Additional CodeList attributes"
    )


class Variable(DictCompatMixin, BaseModel):
    """A clinical data variable (data point) on a form."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    variableName: str = Field(description="Unique identifier for variable within form")
    label: str | None = Field(
        default=None, description="Display prompt/label on the Form for a Subject"
    )
    variableType: str | None = Field(
        default=None, description="Field type (Text, Radio, Date/Time Precision, etc.)"
    )
    sequence: int | None = Field(default=None, description="Display order within form")
    required: str | None = Field(
        default=None, description="Required policy (e.g. 'Yes', 'No', 'Auto Query')"
    )
    format: str | None = Field(default=None, description="Format mask or pattern")
    precision: str | None = Field(default=None, description="Date/Time or number precision")
    codeListOid: str | None = Field(
        default=None, description="Referenced ODM CodeList OID when applicable"
    )
    choices: list[Choice] = Field(
        default_factory=list, description="Allowed choices for categorical variables"
    )
    aliases: list[Alias] = Field(
        default_factory=list, description="CDASH/SDTM aliases on this variable"
    )
    extraAttributes: dict[str, Any] = Field(
        default_factory=dict, description="Unknown columns for this variable"
    )

    @property
    def variable_name(self) -> str:
        """Snake-case alias for variableName matching core Variable models."""
        return self.variableName

    @property
    def variable_type(self) -> str | None:
        """Snake-case alias for variableType matching core Variable models."""
        return self.variableType


class ItemGroup(DictCompatMixin, BaseModel):
    """A CDISC ODM ``<ItemGroupDef>`` grouping variables within a Form or ReferenceData."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    oid: str = Field(description="Unique OID for the ItemGroupDef")
    name: str | None = Field(default=None, description="Human-readable ItemGroupDef name")
    repeating: bool | None = Field(default=None, description="Whether the ItemGroup repeats")
    isReferenceData: bool | None = Field(
        default=None, description="Whether the ItemGroup defines non-subject ReferenceData"
    )
    mandatory: bool | None = Field(
        default=None, description="Whether the ItemGroupRef is mandatory on its parent Form"
    )
    orderNumber: int | None = Field(
        default=None, description="Display order of the ItemGroupRef within its parent Form"
    )
    sasDatasetName: str | None = Field(default=None, description="SAS dataset name")
    domain: str | None = Field(default=None, description="SDTM domain code")
    origin: str | None = Field(default=None, description="CDISC Origin classification")
    role: str | None = Field(default=None, description="ItemGroup role")
    purpose: str | None = Field(default=None, description="CDISC Purpose classification")
    comment: str | None = Field(default=None, description="ItemGroup comment")
    description: str | None = Field(default=None, description="ItemGroup description")
    collectionExceptionConditionOid: str | None = Field(
        default=None, description="Referenced ConditionDef OID on ItemGroupRef"
    )
    variables: list[Variable] = Field(
        default_factory=list, description="Ordered variables belonging to this ItemGroup"
    )
    aliases: list[Alias] = Field(
        default_factory=list, description="CDASH/SDTM aliases on this ItemGroup"
    )
    extraAttributes: dict[str, Any] = Field(
        default_factory=dict, description="Additional ItemGroup attributes"
    )

    @field_validator("repeating", "isReferenceData", "mandatory", mode="before")
    @classmethod
    def _normalize_bool_fields(cls, val: Any) -> bool | None:
        return _coerce_optional_bool(val)


class BusinessLogicRule(DictCompatMixin, BaseModel):
    """An edit check, workflow trigger, or business logic rule."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    id: str | int | None = Field(default=None, description="Unique rule identifier")
    name: str | None = Field(default=None, description="Descriptive name of the rule")
    type: str | None = Field(
        default=None, description="Rule category: Form, Workflow, Query, Approval, Required"
    )
    status: str | None = Field(default=None, description="Rule status (Active, Inactive)")
    form: str | None = Field(
        default=None, description="Form key if rule is form-scoped or attached"
    )
    sequence: int | None = Field(default=None, description="Execution sequence")
    logic: dict[str, Any] | None = Field(
        default=None, description="Structured parsed AST of the business logic"
    )
    logicRawXml: str | None = Field(
        default=None, description="Verbatim XML string (optional, omitted with --no-raw-xml)"
    )
    aliases: list[Alias] = Field(
        default_factory=list, description="CDASH/SDTM aliases on this rule"
    )
    extraAttributes: dict[str, Any] = Field(
        default_factory=dict, description="Additional rule properties or unknown columns"
    )


class Form(DictCompatMixin, BaseModel):
    """A form defining data fields and rules for clinical data entry."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    formKey: str = Field(description="Unique short code/mnemonic for the form")
    formName: str | None = Field(default=None, description="Human-readable form title")
    formId: str | int | None = Field(default=None, description="Unique form identifier")
    formType: str | None = Field(
        default=None, description="Type of form (Subject, Study, Admin, etc.)"
    )
    variables: list[Variable] = Field(
        default_factory=list, description="Variables defined on this form"
    )
    itemGroups: list[ItemGroup] = Field(
        default_factory=list, description="Ordered ItemGroups defined on this form"
    )
    businessLogic: list[BusinessLogicRule] = Field(
        default_factory=list, description="Form-scoped business logic rules"
    )
    aliases: list[Alias] = Field(
        default_factory=list, description="CDASH/SDTM aliases on this form"
    )
    extraAttributes: dict[str, Any] = Field(
        default_factory=dict, description="Unknown columns for this form"
    )

    @model_validator(mode="after")
    def _sync_variables_from_item_groups(self) -> Form:  # noqa: N804
        """Keep ``Form.variables`` populated as the ordered union across ``itemGroups``."""
        if not self.itemGroups:
            return self
        if not self.variables:
            seen_names: set[str] = set()
            union_vars: list[Variable] = []
            for ig in self.itemGroups:
                for var in ig.variables:
                    if var.variableName not in seen_names:
                        seen_names.add(var.variableName)
                        union_vars.append(var)
            self.variables = union_vars
        else:
            existing_names = {var.variableName for var in self.variables}
            for ig in self.itemGroups:
                for var in ig.variables:
                    if var.variableName not in existing_names:
                        existing_names.add(var.variableName)
                        self.variables.append(var)
        return self


def _first_not_none(mapping: dict[str, Any], *keys: str, default: Any = None) -> Any:
    """Return the first value in ``mapping`` for ``keys`` that is not None or empty string."""
    for key in keys:
        if key in mapping:
            val = mapping[key]
            if val is not None and val != "":
                return val
    return default


class DataDictionary(DictCompatMixin, BaseModel):
    """Canonical root data dictionary container."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    metadata: Metadata = Field(default_factory=Metadata)
    forms: list[Form] = Field(default_factory=list)
    referenceItemGroups: list[ItemGroup] = Field(
        default_factory=list,
        description="Standalone ReferenceData ItemGroup definitions not attached to a Form",
    )
    codeLists: list[CodeList] = Field(
        default_factory=list,
        description="Study-level CDISC ODM CodeList definitions",
    )
    unassignedBusinessLogic: list[BusinessLogicRule] = Field(
        default_factory=list,
        description="Business logic not tied to a single form (Workflow, Query, Approval, Required)",
    )

    _form_index_signature: tuple[tuple[int, str, str | int | None], ...] | None = PrivateAttr(
        default=None
    )
    _forms_by_key: dict[str, Form] = PrivateAttr(default_factory=dict)
    _form_key_by_id: dict[str, str] = PrivateAttr(default_factory=dict)
    _compiled_form_plans: dict[str, tuple[Any, Any]] = PrivateAttr(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _handle_legacy_or_flexible_init(cls, data: Any) -> Any:
        """Support legacy initialization via business_logic, choices, forms, questions."""
        if not isinstance(data, dict):
            return data

        # If legacy keywords are provided
        has_legacy = any(k in data for k in ("business_logic", "questions", "choices")) or (
            "forms" in data
            and data["forms"]
            and isinstance(data["forms"][0], dict)
            and "formKey" not in data["forms"][0]
            and ("Form Key" in data["forms"][0] or "Form" in data["forms"][0])
        )

        if not has_legacy:
            return data

        raw_forms = data.get("forms", [])
        raw_questions = data.get("questions", [])
        raw_choices = data.get("choices", [])
        raw_logic = data.get("business_logic", [])

        # Process forms
        forms_map: dict[str, Form] = {}
        for item in raw_forms:
            if isinstance(item, Form):
                forms_map[item.formKey] = item
            elif isinstance(item, dict):
                fk = str(_first_not_none(item, "formKey", "Form Key", "Form", default=""))
                fn = _first_not_none(item, "formName", "Form Name")
                fid = _first_not_none(item, "formId", "Form ID")
                ft = _first_not_none(item, "formType", "Form Type")
                extra = {
                    to_camel_case(k): v
                    for k, v in item.items()
                    if k
                    not in {
                        "formKey",
                        "Form Key",
                        "Form",
                        "formName",
                        "Form Name",
                        "formId",
                        "Form ID",
                        "formType",
                        "Form Type",
                        "variables",
                        "businessLogic",
                    }
                }
                forms_map[fk] = Form(
                    formKey=fk, formName=fn, formId=fid, formType=ft, extraAttributes=extra
                )

        # Process variables (questions)
        var_map: dict[tuple[str, str], Variable] = {}
        for item in raw_questions:
            if isinstance(item, Variable):
                continue
            if isinstance(item, dict):
                fk = str(_first_not_none(item, "Form", "Form Key", "formKey", default=""))
                vname = str(_first_not_none(item, "Variable Name", "variableName", default=""))
                if not fk and not vname:
                    continue
                vtype = _first_not_none(item, "Variable Type", "variableType")
                lbl = _first_not_none(item, "Label", "label")
                req = _first_not_none(item, "Required Field", "Required", "required")
                seq_val = _first_not_none(item, "Sequence", "sequence")
                seq = (
                    int(seq_val)
                    if seq_val is not None
                    and not isinstance(seq_val, bool)
                    and str(seq_val).strip().isdigit()
                    else None
                )
                fmt_raw = _first_not_none(item, "Format", "format")
                fmt = str(fmt_raw) if fmt_raw is not None else None
                prec_raw = _first_not_none(item, "Precision", "precision")
                prec = str(prec_raw) if prec_raw is not None else None
                extra = {
                    to_camel_case(k): v
                    for k, v in item.items()
                    if k
                    not in {
                        "Form",
                        "Form Key",
                        "formKey",
                        "Variable Name",
                        "variableName",
                        "Variable Type",
                        "variableType",
                        "Label",
                        "label",
                        "Required Field",
                        "Required",
                        "required",
                        "Sequence",
                        "sequence",
                        "Format",
                        "format",
                        "Precision",
                        "precision",
                        "choices",
                    }
                }
                var = Variable(
                    variableName=vname,
                    label=lbl,
                    variableType=vtype,
                    sequence=seq,
                    required=req,
                    format=fmt,
                    precision=prec,
                    extraAttributes=extra,
                )
                if fk not in forms_map:
                    forms_map[fk] = Form(formKey=fk)
                forms_map[fk].variables.append(var)
                var_map[(fk, vname)] = var

        # Process choices
        for item in raw_choices:
            if isinstance(item, Choice):
                continue
            if isinstance(item, dict):
                fk = str(_first_not_none(item, "Form", "Form Key", "formKey", default=""))
                vname = str(_first_not_none(item, "Variable Name", "variableName", default=""))
                ctext = str(_first_not_none(item, "Choice Text", "choiceText", default=""))
                cval = str(_first_not_none(item, "Choice Value", "choiceValue", default=""))
                pos_val = _first_not_none(item, "Position", "position")
                pos = (
                    int(pos_val)
                    if pos_val is not None
                    and not isinstance(pos_val, bool)
                    and str(pos_val).strip().isdigit()
                    else None
                )
                extra = {
                    to_camel_case(k): v
                    for k, v in item.items()
                    if k
                    not in {
                        "Form",
                        "Form Key",
                        "formKey",
                        "Variable Name",
                        "variableName",
                        "Choice Text",
                        "choiceText",
                        "Choice Value",
                        "choiceValue",
                        "Position",
                        "position",
                    }
                }
                choice = Choice(
                    choiceText=ctext, choiceValue=cval, position=pos, extraAttributes=extra
                )
                if (fk, vname) in var_map:
                    var_map[(fk, vname)].choices.append(choice)
                else:
                    placeholder_var = Variable(
                        variableName=vname,
                        variableType=_first_not_none(item, "Variable Type", "variableType"),
                        choices=[choice],
                    )
                    if fk not in forms_map:
                        forms_map[fk] = Form(formKey=fk)
                    forms_map[fk].variables.append(placeholder_var)
                    var_map[(fk, vname)] = placeholder_var

        # Process business logic
        unassigned: list[BusinessLogicRule] = []
        for item in raw_logic:
            if isinstance(item, BusinessLogicRule):
                if (item.type or "").strip().lower() == "form" and item.form in forms_map:
                    forms_map[item.form].businessLogic.append(item)
                else:
                    unassigned.append(item)
            elif isinstance(item, dict):
                rtype = _first_not_none(item, "Type", "type")
                rname = _first_not_none(item, "Name", "name")
                rstat = _first_not_none(item, "Status", "status")
                rid = _first_not_none(item, "ID", "id")
                rform_raw = _first_not_none(item, "Form", "form")
                rform = str(rform_raw) if rform_raw is not None else None
                rseq_val = _first_not_none(item, "Sequence", "sequence")
                rseq = (
                    int(rseq_val)
                    if rseq_val is not None
                    and not isinstance(rseq_val, bool)
                    and str(rseq_val).strip().isdigit()
                    else None
                )

                raw_logic_val = _first_not_none(
                    item,
                    "Logic",
                    "logic",
                    "LogicRawXml",
                    "logicRawXml",
                    "ruleXml",
                    "xml",
                )
                logic_ast: dict[str, Any] | None = None
                xml_content: str | None = None
                if isinstance(raw_logic_val, dict):
                    logic_ast = raw_logic_val
                    raw_xml = _first_not_none(item, "LogicRawXml", "logicRawXml")
                    if isinstance(raw_xml, str):
                        xml_content = raw_xml
                elif isinstance(raw_logic_val, str) and raw_logic_val.strip():
                    xml_content = raw_logic_val
                    try:
                        from .logic import parse_logic_xml

                        logic_ast = parse_logic_xml(raw_logic_val)
                    except ValueError as exc:
                        malformed_err = str(exc)
                    except Exception:
                        malformed_err = None
                    else:
                        malformed_err = None
                else:
                    malformed_err = None

                extra = {
                    to_camel_case(k): v
                    for k, v in item.items()
                    if k
                    not in {
                        "Type",
                        "type",
                        "Name",
                        "name",
                        "Status",
                        "status",
                        "ID",
                        "id",
                        "Form",
                        "form",
                        "Sequence",
                        "sequence",
                        "Logic",
                        "logic",
                        "LogicRawXml",
                        "logicRawXml",
                        "ruleXml",
                        "rulexml",
                        "xml",
                        "XML",
                        "businessLogic",
                    }
                }
                if isinstance(raw_logic_val, str) and raw_logic_val.strip() and malformed_err:
                    extra.setdefault("malformedLogicXml", malformed_err)
                rule = BusinessLogicRule(
                    id=rid,
                    name=rname,
                    type=rtype,
                    status=rstat,
                    form=rform,
                    sequence=rseq,
                    logic=logic_ast,
                    logicRawXml=xml_content,
                    extraAttributes=extra,
                )
                if (rtype or "").strip().lower() == "form" and rform in forms_map:
                    forms_map[rform].businessLogic.append(rule)
                else:
                    unassigned.append(rule)

        raw_meta = data.get("metadata")
        if isinstance(raw_meta, Metadata):
            meta_obj = raw_meta
        elif isinstance(raw_meta, dict):
            meta_known = {k: v for k, v in raw_meta.items() if k in Metadata.model_fields}
            meta_extra = dict(meta_known.get("extraAttributes") or {})
            for k, v in raw_meta.items():
                if k not in Metadata.model_fields:
                    meta_extra[to_camel_case(k)] = v
            if meta_extra:
                meta_known["extraAttributes"] = meta_extra
            meta_obj = Metadata(**meta_known)
        else:
            meta_obj = Metadata()

        top_extra = {
            to_camel_case(k): v
            for k, v in data.items()
            if k
            not in {
                "metadata",
                "forms",
                "questions",
                "choices",
                "business_logic",
                "referenceItemGroups",
                "codeLists",
                "unassignedBusinessLogic",
            }
        }
        if top_extra:
            meta_obj.extraAttributes.update(top_extra)

        existing_unassigned = data.get("unassignedBusinessLogic")
        if isinstance(existing_unassigned, list):
            unassigned = [*existing_unassigned, *unassigned]

        res_data: dict[str, Any] = {
            "metadata": meta_obj,
            "forms": list(forms_map.values()),
            "unassignedBusinessLogic": unassigned,
        }
        if "referenceItemGroups" in data:
            res_data["referenceItemGroups"] = data["referenceItemGroups"]
        if "codeLists" in data:
            res_data["codeLists"] = data["codeLists"]
        return res_data

    def _capability_flag(self, flag_name: str) -> bool:
        """Resolve a schema capability flag from metadata without altering schemaVersion."""
        meta = self.metadata
        if meta is not None:
            extra = meta.extraAttributes
            if isinstance(extra, dict):
                caps = extra.get("capabilities")
                if isinstance(caps, dict):
                    val = caps.get(flag_name)
                    if isinstance(val, bool):
                        return val
            source = meta.source.strip().lower() if isinstance(meta.source, str) else ""
            if source == "api":
                return False
        return True

    @property
    def enforces_required(self) -> bool:
        """Return True when this dictionary authoritatively carries required policies."""
        return self._capability_flag("enforces_required")

    @property
    def enforces_choices(self) -> bool:
        """Return True when this dictionary authoritatively carries choice constraints."""
        return self._capability_flag("enforces_choices")

    @property
    def enforces_bounds(self) -> bool:
        """Return True when this dictionary authoritatively carries range/length bounds."""
        return self._capability_flag("enforces_bounds")

    @property
    def enforces_rules(self) -> bool:
        """Return True when this dictionary authoritatively carries business logic rules."""
        return self._capability_flag("enforces_rules")

    @property
    def questions(self) -> list[Variable]:
        """Backward-compatible access to all variables as questions."""
        return [v for f in self.forms for v in f.variables]

    @property
    def choices(self) -> list[Choice]:
        """Backward-compatible access to all choices."""
        return [c for f in self.forms for v in f.variables for c in v.choices]

    @property
    def business_logic(self) -> list[Any]:
        """Backward-compatible access to all business logic rules."""
        res: list[Any] = []
        for f in self.forms:
            res.extend(f.businessLogic)
        res.extend(self.unassignedBusinessLogic)
        return res

    def _ensure_form_indexes(self) -> tuple[dict[str, Form], dict[str, str]]:
        """Return cached ``(forms_by_key, form_key_by_id)`` rebuilt when ``self.forms`` changes."""
        sig = tuple((id(form), form.formKey, form.formId) for form in self.forms)
        with _DATADICT_CACHE_LOCK:
            if self._form_index_signature == sig:
                return self._forms_by_key, self._form_key_by_id
            forms_by_key: dict[str, Form] = {}
            form_key_by_id: dict[str, str] = {}
            for form in self.forms:
                if form.formKey not in forms_by_key:
                    forms_by_key[form.formKey] = form
                if form.formId is not None and form.formId != "":
                    fid_str = str(form.formId).strip()
                    if fid_str and fid_str not in form_key_by_id:
                        form_key_by_id[fid_str] = form.formKey
            self._forms_by_key = forms_by_key
            self._form_key_by_id = form_key_by_id
            self._form_index_signature = sig
            return forms_by_key, form_key_by_id

    def _form_plan_signature(self, form: Form) -> tuple[Any, ...]:
        """Return a lightweight structural signature guarding compiled plans for ``form``."""
        form_extra = _freeze_signature_value(form.extraAttributes) if form.extraAttributes else None
        vars_sig = tuple(
            (
                id(var),
                var.variableName,
                var.variableType,
                var.required,
                var.format,
                var.precision,
                var.codeListOid,
                tuple((ch.choiceValue, ch.choiceText) for ch in var.choices) if var.choices else (),
                _freeze_signature_value(var.extraAttributes) if var.extraAttributes else None,
            )
            for var in form.variables
        )
        form_rules_sig = (
            tuple(_rule_signature(r) for r in form.businessLogic) if form.businessLogic else ()
        )
        unassigned_rules_sig = (
            tuple(_rule_signature(r) for r in self.unassignedBusinessLogic)
            if self.unassignedBusinessLogic
            else ()
        )
        return (id(form), form.formKey, form_extra, vars_sig, form_rules_sig, unassigned_rules_sig)

    def form_for_key(self, form_key: str) -> Form | None:
        """Return the Form model matching ``form_key``, or None if absent."""
        forms_by_key, _ = self._ensure_form_indexes()
        return forms_by_key.get(form_key)

    def variables_for_form(self, form_key: str) -> dict[str, Variable]:
        """Return a mapping of variable names to Variable definitions for ``form_key``."""
        form = self.form_for_key(form_key)
        if form is None:
            return {}
        return {var.variableName: var for var in form.variables if var.variableName}

    def form_key_from_id(self, form_id: int | str) -> str | None:
        """Resolve a ``formKey`` from a numeric or string ``formId``."""
        if isinstance(form_id, bool) or form_id is None or form_id == "":
            return None
        target_str = str(form_id).strip()
        if not target_str:
            return None
        _, form_key_by_id = self._ensure_form_indexes()
        return form_key_by_id.get(target_str)

    def _unassigned_rule_matches_form(
        self,
        rule: BusinessLogicRule,
        form: Form | None,
        form_key: str,
    ) -> bool:
        """Return True if an unassigned rule with form=None applies to ``form_key``."""
        if form is None:
            return False
        from .logic import LogicTreeEvaluator

        meta = LogicTreeEvaluator().extract_rule_metadata(rule)
        if meta is None or meta.is_cross_scope:
            return False

        referenced_vars = {
            v for cond in meta.conditions for v in (cond.variable, cond.compare_variable) if v
        }
        if not referenced_vars:
            target_vars = rule.extraAttributes.get("targetVariables")
            if isinstance(target_vars, list):
                referenced_vars = {str(v).strip() for v in target_vars if str(v).strip()}
        if not referenced_vars:
            return False

        form_vars = {var.variableName for var in form.variables if var.variableName}
        if meta.form is not None:
            if meta.form != form_key:
                return False
            if not form_vars:
                return True
            return referenced_vars.issubset(form_vars) or all(
                v in form_vars or f"{form_key}.{v}" in form_vars for v in referenced_vars
            )

        return bool(form_vars) and referenced_vars.issubset(form_vars)

    def rules_for_form(self, form_key: str) -> list[BusinessLogicRule]:
        """Return all business logic rules scoped or attached to ``form_key``."""
        rules: list[BusinessLogicRule] = []
        seen_ids: set[int] = set()
        form = self.form_for_key(form_key)
        if form is not None:
            for rule in form.businessLogic:
                rules.append(rule)
                seen_ids.add(id(rule))
        for rule in self.unassignedBusinessLogic:
            if id(rule) in seen_ids:
                continue
            rule_form = (
                rule.form.strip() if isinstance(rule.form, str) and rule.form.strip() else None
            )
            if rule_form == form_key or (
                rule_form is None
                and (rule.logic is not None or rule.logicRawXml)
                and self._unassigned_rule_matches_form(rule, form, form_key)
            ):
                rules.append(rule)
        return rules

    def __eq__(self, other: Any) -> bool:
        """Compare data dictionaries ignoring generatedAt timestamp."""
        if not isinstance(other, DataDictionary):
            return False
        return (
            self.metadata == other.metadata
            and self.forms == other.forms
            and self.referenceItemGroups == other.referenceItemGroups
            and self.codeLists == other.codeLists
            and self.unassignedBusinessLogic == other.unassignedBusinessLogic
        )

    def __hash__(self) -> int:
        """Hash method based on object identity."""
        return id(self)
