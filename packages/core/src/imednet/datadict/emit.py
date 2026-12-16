"""Canonical JSON and CDISC ODM XML emission for iMednet Data Dictionary."""

from __future__ import annotations

import copy
import functools
import json
import re

# Serialization only: this module never parses XML; defusedxml has no Element builder.
import xml.etree.ElementTree as ET  # nosemgrep: python.lang.security.use-defused-xml.use-defused-xml
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from io import StringIO
from pathlib import Path
from tempfile import SpooledTemporaryFile
from typing import Any, BinaryIO, TextIO

from imednet.utils.security import (
    SensitivityRegistry,
    build_study_sensitivity_registry,
    sanitize_diagnostic_text,
)
from imednet.utils.tabular import MASKED_SENTINEL

from .exchange import (
    OdmAdminData,
    OdmAnnotation,
    OdmArchive,
    OdmAuditRecord,
    OdmClinicalData,
    OdmFlag,
    OdmFormData,
    OdmItemData,
    OdmItemGroupData,
    OdmMetaDataVersion,
    OdmReferenceData,
    OdmSignature,
    OdmSubjectData,
)
from .models import (
    Alias,
    BusinessLogicRule,
    Choice,
    CodeList,
    DataDictionary,
    Form,
    ItemGroup,
    Variable,
)
from .normalize import (
    normalize_form_id,
    normalize_measurement_units,
    normalize_variable_bounds,
    normalize_variable_type,
)

ODM_NS = "http://www.cdisc.org/ns/odm/v1.3"
IMEDNET_NS = "http://www.imednet.com/ns/odm/metadata"

_ROUNDTRIP_VENDOR_VARIABLE_TYPES: frozenset[str] = frozenset(
    {"Calculation", "Slider", "File", "Descriptive", "Date DMY", "DateTime DMY"}
)
_PRESERVED_ODM_DATA_TYPES: frozenset[str] = frozenset(
    {
        "partialDate",
        "incompleteDate",
        "partialDatetime",
        "incompleteDatetime",
        "partialTime",
        "incompleteTime",
        "durationDatetime",
        "intervalDatetime",
        "URI",
    }
)


def _sort_key_int_then_str(num: int | None, text: str | None) -> tuple[int, int, str]:
    """Helper for stable sorting where None numbers sort last."""
    is_none = 1 if num is None else 0
    val = num if num is not None else 0
    return (is_none, val, text or "")


def _format_odm_yes_no(value: Any, *, default: str = "No") -> str:
    """Format a boolean or string scalar into a CDISC ODM ``yesOrNo`` attribute value."""
    if value is None:
        return default
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, int):
        return "Yes" if value != 0 else "No"
    text = str(value).strip()
    if not text:
        return default
    lowered = text.lower()
    if lowered in {"yes", "y", "true", "1"}:
        return "Yes"
    if lowered in {"no", "n", "false", "0"}:
        return "No"
    return text


def _format_odm_decimal(value: float | int) -> str:
    """Format an integer or float as an XSD 1.0 ``xs:decimal`` without scientific notation."""
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    dec = Decimal(str(value))
    formatted = format(dec, "f")
    if "." in formatted:
        formatted = formatted.rstrip("0").rstrip(".")
    return formatted or "0"


def _emit_aliases(
    parent: ET.Element,
    aliases: Sequence[Alias | dict[str, Any]],
    *,
    default_context: str = "CDASH",
) -> None:
    """Emit ordered ``<Alias Context="..." Name="..."/>`` child elements."""
    for alias in aliases:
        if isinstance(alias, Alias):
            ctx = alias.context.strip() or default_context
            name = alias.name.strip()
        elif isinstance(alias, dict):
            raw_ctx = alias.get("context")
            ctx = (
                str(raw_ctx).strip()
                if raw_ctx is not None and str(raw_ctx).strip()
                else default_context
            )
            raw_name = alias.get("name")
            name = str(raw_name).strip() if raw_name is not None else ""
        else:
            continue
        if name:
            ET.SubElement(parent, f"{{{ODM_NS}}}Alias", {"Context": ctx, "Name": name})


def _ordered_form_variables(form: Form) -> list[Variable]:
    """Return deterministic ordered variables on *form*, preserving multi-group union order."""
    if not form.itemGroups:
        return sorted(
            form.variables,
            key=lambda v: _sort_key_int_then_str(v.sequence, v.variableName),
        )
    by_name: dict[str, Variable] = {v.variableName: v for v in form.variables}
    ordered: list[Variable] = []
    seen: set[str] = set()
    sorted_igs = sorted(
        form.itemGroups,
        key=lambda ig: _sort_key_int_then_str(ig.orderNumber, ig.oid),
    )
    for ig in sorted_igs:
        sorted_ig_vars = sorted(
            ig.variables,
            key=lambda v: _sort_key_int_then_str(v.sequence, v.variableName),
        )
        for ig_var in sorted_ig_vars:
            if ig_var.variableName not in seen:
                seen.add(ig_var.variableName)
                ordered.append(by_name.get(ig_var.variableName, ig_var))
    for direct_var in sorted(
        form.variables,
        key=lambda v: _sort_key_int_then_str(v.sequence, v.variableName),
    ):
        if direct_var.variableName not in seen:
            seen.add(direct_var.variableName)
            ordered.append(direct_var)
    return ordered


def sort_data_dictionary(datadict: DataDictionary) -> DataDictionary:
    """Return a deep copy of DataDictionary with deterministic ordering.

    Ordering guarantees:
    - Forms sorted by formKey.
    - ItemGroups on each form sorted by orderNumber, then oid; variables sorted within each group.
    - Variables on each form ordered as the union across sorted ItemGroups (or sequence, then variableName).
    - Choices on each variable and CodeList sorted by position, then choiceValue.
    - Business logic rules sorted by sequence, then id.
    """
    sorted_dict = copy.deepcopy(datadict)

    # 1. Sort forms by formKey
    sorted_dict.forms.sort(key=lambda f: f.formKey or "")

    for form in sorted_dict.forms:
        if form.itemGroups:
            form.itemGroups.sort(key=lambda ig: _sort_key_int_then_str(ig.orderNumber, ig.oid))
            for ig in form.itemGroups:
                ig.variables.sort(key=lambda v: _sort_key_int_then_str(v.sequence, v.variableName))
                for ig_var in ig.variables:
                    ig_var.choices.sort(
                        key=lambda c: _sort_key_int_then_str(c.position, c.choiceValue)
                    )
            form.variables = _ordered_form_variables(form)
        else:
            form.variables.sort(key=lambda v: _sort_key_int_then_str(v.sequence, v.variableName))
        # 3. Sort choices on each variable
        for var in form.variables:
            var.choices.sort(key=lambda c: _sort_key_int_then_str(c.position, c.choiceValue))
        # 4. Sort business logic rules on each form
        form.businessLogic.sort(
            key=lambda r: _sort_key_int_then_str(r.sequence, str(r.id) if r.id is not None else "")
        )

    # 5. Sort standalone referenceItemGroups and codeLists
    sorted_dict.referenceItemGroups.sort(
        key=lambda ig: _sort_key_int_then_str(ig.orderNumber, ig.oid)
    )
    for ref_ig in sorted_dict.referenceItemGroups:
        ref_ig.variables.sort(key=lambda v: _sort_key_int_then_str(v.sequence, v.variableName))
        for ref_var in ref_ig.variables:
            ref_var.choices.sort(key=lambda c: _sort_key_int_then_str(c.position, c.choiceValue))

    sorted_dict.codeLists.sort(key=lambda cl: cl.oid or "")
    for cl in sorted_dict.codeLists:
        cl.choices.sort(key=lambda c: _sort_key_int_then_str(c.position, c.choiceValue))

    # 6. Sort unassigned business logic rules
    sorted_dict.unassignedBusinessLogic.sort(
        key=lambda r: _sort_key_int_then_str(r.sequence, str(r.id) if r.id is not None else "")
    )

    return sorted_dict


def _clean_extra_attributes(data: Any) -> Any:
    """Recursively strip empty extraAttributes dictionaries to keep JSON minimal."""
    if isinstance(data, dict):
        cleaned: dict[str, Any] = {}
        for k, v in data.items():
            if k == "extraAttributes" and isinstance(v, dict) and not v:
                continue
            cleaned[k] = _clean_extra_attributes(v)
        return cleaned
    if isinstance(data, list):
        return [_clean_extra_attributes(x) for x in data]
    return data


def to_json(
    datadict: DataDictionary,
    *,
    indent: int = 2,
    exclude_generated_at: bool = False,
) -> str:
    """Serialize DataDictionary to canonical, deterministic JSON.

    Args:
        datadict: DataDictionary instance.
        indent: Indentation level (default: 2 spaces).
        exclude_generated_at: If True, omit metadata.generatedAt for deterministic diffs/tests.

    Returns:
        Canonical JSON string encoded with UTF-8 representation.
    """
    sorted_dict = sort_data_dictionary(datadict)
    data = sorted_dict.model_dump(mode="json", exclude_none=True)

    if exclude_generated_at and "metadata" in data and "generatedAt" in data["metadata"]:
        del data["metadata"]["generatedAt"]

    cleaned = _clean_extra_attributes(data)
    return json.dumps(cleaned, indent=indent, ensure_ascii=False) + "\n"


def to_file(
    datadict: DataDictionary,
    file_path: Path | str,
    *,
    indent: int = 2,
    exclude_generated_at: bool = False,
) -> None:
    """Write canonical DataDictionary JSON to a UTF-8 encoded file.

    Args:
        datadict: DataDictionary instance.
        file_path: Destination file path.
        indent: Indentation level.
        exclude_generated_at: If True, omit metadata.generatedAt.
    """
    path = Path(file_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    json_str = to_json(datadict, indent=indent, exclude_generated_at=exclude_generated_at)
    path.write_text(json_str, encoding="utf-8")


def _map_to_odm_datatype(
    var_type: str | None,
    *,
    precision: str | None = None,
    has_choices: bool = False,
    extra_attributes: dict[str, Any] | None = None,
) -> tuple[str, str | None]:
    """Map canonical iMednet variableType to CDISC ODM DataType and ControlType."""
    if isinstance(extra_attributes, dict):
        odm_dt = extra_attributes.get("odmDataType")
        if isinstance(odm_dt, str) and odm_dt.strip() in _PRESERVED_ODM_DATA_TYPES:
            return odm_dt.strip(), None
    if isinstance(var_type, str) and var_type.strip() in _PRESERVED_ODM_DATA_TYPES:
        return var_type.strip(), None

    vt_norm = normalize_variable_type(var_type, precision=precision)
    if not vt_norm:
        return "text", ("RadioButton" if has_choices else None)
    if vt_norm in ("Date", "Date DMY"):
        return "date", None
    if vt_norm in ("DateTime", "DateTime DMY"):
        return "datetime", None
    if vt_norm == "Checkbox":
        return "text", "Checkbox"
    if vt_norm in _ROUNDTRIP_VENDOR_VARIABLE_TYPES:
        return "text", None
    if vt_norm == "Integer":
        return "integer", None
    if vt_norm == "Float":
        return "float", None
    if vt_norm == "Time":
        return "time", None
    if vt_norm == "Boolean":
        return "boolean", None
    if vt_norm == "Radio":
        return "text", "RadioButton"
    if vt_norm == "Single Select":
        return "text", "SingleSelect"
    if vt_norm == "Multi Select":
        return "text", "MultiSelect"
    if vt_norm == "Text":
        return "text", ("Text" if has_choices else None)
    return "text", ("RadioButton" if has_choices else None)


def _extract_sdtm_attr(obj: Any, key: str) -> str | None:
    """Extract and validate a non-empty SDTM attribute from a form or variable model."""
    if obj is None:
        return None
    val: Any = getattr(obj, key, None)
    if val is None and hasattr(obj, "get"):
        val = obj.get(key)
    if val is None:
        extra = getattr(obj, "extraAttributes", None)
        if isinstance(extra, dict):
            val = extra.get(key)
    if val is not None:
        cleaned = str(val).strip()
        if cleaned:
            return cleaned
    return None


def _freeze_value(value: Any) -> Any:
    """Convert nested dicts and lists into immutable hashable structures for signatures."""
    if isinstance(value, dict):
        return tuple(sorted((str(k), _freeze_value(v)) for k, v in value.items()))
    if isinstance(value, list):
        return tuple(_freeze_value(v) for v in value)
    return value


def _choices_signature(choices: list[Choice]) -> tuple[Any, ...]:
    """Compute an immutable signature for a sorted Choice collection."""
    sorted_choices = sorted(
        choices, key=lambda c: _sort_key_int_then_str(c.position, c.choiceValue)
    )
    return tuple(
        (
            c.choiceValue,
            c.choiceText,
            c.position if c.position is not None else idx,
            c.rank,
            tuple((a.context, a.name) for a in c.aliases),
            _freeze_value(c.extraAttributes),
            _freeze_value(c.model_extra or {}),
        )
        for idx, c in enumerate(sorted_choices, 1)
    )


def _codelist_signature(var: Variable) -> tuple[str, tuple[Any, ...]] | None:
    """Compute an equivalence signature for an ODM CodeList, or None when unchoiced."""
    if not var.choices:
        return None
    datatype, _ = _map_to_odm_datatype(
        var.variableType,
        precision=var.precision,
        has_choices=True,
        extra_attributes=var.extraAttributes,
    )
    cl_dtype = datatype if datatype in ("integer", "float", "text") else "text"
    return (cl_dtype, _choices_signature(var.choices))


def _item_def_signature(var: Variable) -> Any:
    """Compute an equivalence signature for an ODM ItemDef + CodeList definition."""
    choices_sig = _choices_signature(var.choices)
    excluded_keys = {
        "Domain",
        "SASDatasetName",
        "Purpose",
        "methodOid",
        "collectionExceptionConditionOid",
        "Role",
        "role",
        "RoleCodeListOID",
        "roleCodeListOid",
        "itemOID",
    }
    merged_extra = {k: v for k, v in (var.model_extra or {}).items() if k not in excluded_keys}
    for k, v in var.extraAttributes.items():
        if k not in excluded_keys:
            merged_extra[k] = v
    sdtm_sig = tuple(
        _extract_sdtm_attr(var, key) for key in ("SDSVarName", "SASFieldName", "Origin", "Comment")
    )
    return (
        var.label,
        normalize_variable_type(var.variableType, precision=var.precision) or var.variableType,
        _map_to_odm_datatype(
            var.variableType,
            precision=var.precision,
            has_choices=bool(var.choices),
            extra_attributes=var.extraAttributes,
        ),
        var.format,
        var.precision,
        var.codeListOid,
        tuple((a.context, a.name) for a in var.aliases),
        sdtm_sig,
        _freeze_value(normalize_measurement_units(var.extraAttributes)),
        _freeze_value(normalize_variable_bounds(var.extraAttributes)),
        choices_sig,
        _freeze_value(merged_extra),
    )


def _default_unwrapped_name(item_oid: str, form_key: str, ig_oid: str | None = None) -> str:
    """Return the variableName that ODM import infers from item_oid without VariableName."""
    raw_oid = item_oid.strip()
    prefixes: list[str] = []
    if form_key:
        prefixes.extend([f"IT.{form_key}.", f"{form_key}."])
        for f_lead in ("F.", "F_", "FORM.", "FORM_"):
            if form_key.startswith(f_lead) and len(form_key) > len(f_lead):
                f_stem = form_key[len(f_lead) :]
                prefixes.extend([f"IT.{f_stem}.", f"{f_stem}."])
    eff_ig = ig_oid if ig_oid else f"IG_{form_key}"
    if eff_ig:
        prefixes.append(f"{eff_ig}.")
        for ig_lead in ("IG.", "IG_"):
            if eff_ig.startswith(ig_lead) and len(eff_ig) > len(ig_lead):
                ig_stem = eff_ig[len(ig_lead) :]
                prefixes.extend([f"IT.{ig_stem}.", f"{ig_stem}."])
    for prefix in prefixes:
        if raw_oid.startswith(prefix):
            suffix = raw_oid[len(prefix) :].strip()
            if suffix:
                return suffix
    return raw_oid


def _allocate_unscoped_oid(var_name: str, used_oids: set[str]) -> str:
    """Allocate a globally unique unprefixed OID for a non-colliding variable definition."""
    base_var = var_name.strip() or "ITEM"
    if base_var not in used_oids:
        used_oids.add(base_var)
        return base_var
    counter = 2
    while True:
        fallback = f"IT.{base_var}__{counter}"
        if fallback not in used_oids:
            used_oids.add(fallback)
            return fallback
        counter += 1


def _allocate_scoped_oid(
    form_key: str,
    var_name: str,
    used_oids: set[str],
    reserved_raw_names: set[str],
) -> str:
    """Allocate a globally unique form-scoped OID without colliding with raw or prior OIDs."""
    base_var = var_name.strip() or "ITEM"
    prefix = f"IT.{form_key}.{base_var}" if form_key else f"IT.{base_var}"
    if prefix not in used_oids and prefix not in reserved_raw_names:
        used_oids.add(prefix)
        return prefix

    counter = 2
    while True:
        fallback = f"{prefix}__{counter}"
        if fallback not in used_oids and fallback not in reserved_raw_names:
            used_oids.add(fallback)
            return fallback
        counter += 1


def _allocate_codelist_oid(prefix: str, used_oids: set[str]) -> str:
    """Allocate a globally unique ODM CodeList OID from a candidate prefix."""
    if prefix not in used_oids:
        used_oids.add(prefix)
        return prefix
    counter = 2
    while True:
        fallback = f"{prefix}__{counter}"
        if fallback not in used_oids:
            used_oids.add(fallback)
            return fallback
        counter += 1


def _allocate_codelist_oids(
    sorted_forms: list[Form],
    sorted_vars_by_form: list[list[Variable]],
    *,
    explicit_codelists: dict[str, CodeList] | None = None,
) -> tuple[dict[tuple[int, int], str], list[tuple[str, str, str, list[Choice]]]]:
    """Allocate shared CL_{variableName} or form-qualified CL.{formKey}.{variableName} OIDs."""
    explicit_cls = explicit_codelists or {}
    explicit_matched_occ: dict[tuple[int, int], str] = {}
    cl_sigs_by_var_name: dict[str, set[Any]] = {}
    cl_sig_by_occ: dict[tuple[int, int], tuple[str, tuple[Any, ...]] | None] = {}
    for f_idx, sorted_vars in enumerate(sorted_vars_by_form):
        for v_idx, var in enumerate(sorted_vars):
            if var.codeListOid and var.codeListOid in explicit_cls:
                exp_cl = explicit_cls[var.codeListOid]
                if (exp_cl.externalCodeList and not var.choices) or (
                    _choices_signature(var.choices) == _choices_signature(exp_cl.choices)
                ):
                    explicit_matched_occ[(f_idx, v_idx)] = exp_cl.oid
                    cl_sig_by_occ[(f_idx, v_idx)] = None
                    continue
            cl_sig = _codelist_signature(var)
            cl_sig_by_occ[(f_idx, v_idx)] = cl_sig
            cl_sigs_by_var_name.setdefault(var.variableName, set()).add(cl_sig)

    divergent_cl_names = {v_name for v_name, sigs in cl_sigs_by_var_name.items() if len(sigs) > 1}
    used_cl_oids: set[str] = set(explicit_cls.keys())
    unscoped_cl_by_name: dict[str, str] = {}
    scoped_cl_by_group: dict[tuple[str, str, Any], str] = {}

    for f_idx, sorted_vars in enumerate(sorted_vars_by_form):
        for v_idx, var in enumerate(sorted_vars):
            if (
                cl_sig_by_occ[(f_idx, v_idx)] is not None
                and var.variableName not in divergent_cl_names
                and var.variableName not in unscoped_cl_by_name
            ):
                base_var = var.variableName.strip() or "ITEM"
                unscoped_cl_by_name[var.variableName] = _allocate_codelist_oid(
                    f"CL_{base_var}",
                    used_cl_oids,
                )

    cl_oid_by_occ: dict[tuple[int, int], str] = dict(explicit_matched_occ)
    emitted_codelists: set[str] = set(explicit_cls.keys())
    codelist_elements: list[tuple[str, str, str, list[Choice]]] = []
    for f_idx, form in enumerate(sorted_forms):
        for v_idx, var in enumerate(sorted_vars_by_form[f_idx]):
            if (f_idx, v_idx) in explicit_matched_occ:
                continue
            cl_sig = cl_sig_by_occ[(f_idx, v_idx)]
            if cl_sig is None:
                continue
            cl_dtype, _ = cl_sig
            base_var = var.variableName.strip() or "ITEM"
            if var.variableName in divergent_cl_names:
                group_key = (form.formKey, var.variableName, cl_sig)
                cl_oid = scoped_cl_by_group.get(group_key)
                if cl_oid is None:
                    prefix = f"CL.{form.formKey}.{base_var}" if form.formKey else f"CL.{base_var}"
                    cl_oid = _allocate_codelist_oid(prefix, used_cl_oids)
                    scoped_cl_by_group[group_key] = cl_oid
                cl_name = (
                    f"{form.formKey}.{base_var} CodeList"
                    if form.formKey
                    else f"{base_var} CodeList"
                )
            else:
                cl_oid = unscoped_cl_by_name[var.variableName]
                cl_name = f"{base_var} CodeList"

            cl_oid_by_occ[(f_idx, v_idx)] = cl_oid
            if cl_oid not in emitted_codelists:
                emitted_codelists.add(cl_oid)
                codelist_elements.append((cl_oid, cl_name, cl_dtype, var.choices))

    return cl_oid_by_occ, codelist_elements


def _allocate_item_oids(
    sorted_forms: list[Form],
) -> tuple[list[list[Variable]], dict[tuple[int, int], str], dict[str, list[str]]]:
    """Allocate globally unique ODM ItemDef OIDs across unscoped and form-scoped variables."""
    sorted_vars_by_form: list[list[Variable]] = [_ordered_form_variables(f) for f in sorted_forms]

    sigs_by_var_name: dict[str, set[Any]] = {}
    sig_by_occ: dict[tuple[int, int], Any] = {}
    reserved_raw_names: set[str] = set()
    for f_idx, sorted_vars in enumerate(sorted_vars_by_form):
        for v_idx, var in enumerate(sorted_vars):
            sig = _item_def_signature(var)
            sig_by_occ[(f_idx, v_idx)] = sig
            sigs_by_var_name.setdefault(var.variableName, set()).add(sig)
            if stripped_name := var.variableName.strip():
                reserved_raw_names.add(stripped_name)

    scoped_var_names = {v_name for v_name, sigs in sigs_by_var_name.items() if len(sigs) > 1}
    used_item_oids: set[str] = set()
    preserved_oid_by_occ: dict[tuple[int, int], str] = {}
    preserved_sig_by_oid: dict[str, Any] = {}
    for f_idx, sorted_vars in enumerate(sorted_vars_by_form):
        for v_idx, var in enumerate(sorted_vars):
            raw_pres = var.extraAttributes.get("itemOID")
            pres_oid = raw_pres.strip() if isinstance(raw_pres, str) else ""
            if pres_oid:
                sig = sig_by_occ[(f_idx, v_idx)]
                existing_sig = preserved_sig_by_oid.get(pres_oid)
                if existing_sig is None or existing_sig == sig:
                    preserved_sig_by_oid[pres_oid] = sig
                    preserved_oid_by_occ[(f_idx, v_idx)] = pres_oid
                    used_item_oids.add(pres_oid)

    unscoped_oid_by_name: dict[str, str] = {}
    scoped_oid_by_group: dict[tuple[str, str, Any], str] = {}

    # Pass 1: Reserve unprefixed OIDs for variables with a single consistent definition
    for f_idx, sorted_vars in enumerate(sorted_vars_by_form):
        for v_idx, var in enumerate(sorted_vars):
            if (f_idx, v_idx) in preserved_oid_by_occ:
                continue
            if (
                var.variableName not in scoped_var_names
                and var.variableName not in unscoped_oid_by_name
            ):
                unscoped_oid_by_name[var.variableName] = _allocate_unscoped_oid(
                    var.variableName,
                    used_item_oids,
                )

    # Pass 2: Allocate collision-free form-scoped OIDs for variables with distinct definitions
    oid_by_occ: dict[tuple[int, int], str] = {}
    referencing_forms_by_oid: dict[str, list[str]] = {}
    for f_idx, form in enumerate(sorted_forms):
        sorted_vars = sorted_vars_by_form[f_idx]
        for v_idx, var in enumerate(sorted_vars):
            if (f_idx, v_idx) in preserved_oid_by_occ:
                item_oid = preserved_oid_by_occ[(f_idx, v_idx)]
            elif var.variableName in scoped_var_names:
                group_key = (form.formKey, var.variableName, sig_by_occ[(f_idx, v_idx)])
                cached_scoped = scoped_oid_by_group.get(group_key)
                if cached_scoped is None:
                    cached_scoped = _allocate_scoped_oid(
                        form.formKey,
                        var.variableName,
                        used_item_oids,
                        reserved_raw_names,
                    )
                    scoped_oid_by_group[group_key] = cached_scoped
                item_oid = cached_scoped
            else:
                item_oid = unscoped_oid_by_name[var.variableName]

            oid_by_occ[(f_idx, v_idx)] = item_oid
            ref_forms = referencing_forms_by_oid.setdefault(item_oid, [])
            if form.formKey not in ref_forms:
                ref_forms.append(form.formKey)

    return sorted_vars_by_form, oid_by_occ, referencing_forms_by_oid


def _collect_study_measurement_units(
    datadicts: Sequence[DataDictionary],
) -> list[dict[str, str]]:
    """Collect deduplicated MeasurementUnit definitions across one or more DataDictionaries."""
    units_by_oid: dict[str, dict[str, str]] = {}
    ordered_units: list[dict[str, str]] = []

    def _register(unit_dict: dict[str, str]) -> None:
        oid = unit_dict["oid"]
        if oid not in units_by_oid:
            units_by_oid[oid] = unit_dict
            ordered_units.append(unit_dict)

    def _register_var_units(var: Variable) -> None:
        for u in normalize_measurement_units(var.extraAttributes):
            _register(u)
        for rc in normalize_variable_bounds(var.extraAttributes):
            if rc_mu := rc.get("measurementUnitOid"):
                rc_oid = str(rc_mu).strip()
                if rc_oid:
                    _register({"oid": rc_oid, "name": rc_oid, "symbol": rc_oid})

    for dd in datadicts:
        for u in normalize_measurement_units(dd.metadata.extraAttributes):
            _register(u)

        for form in sorted(dd.forms, key=lambda f: f.formKey or ""):
            for var in _ordered_form_variables(form):
                _register_var_units(var)
            for ig in form.itemGroups:
                for ig_var in ig.variables:
                    _register_var_units(ig_var)

        for ref_ig in sorted(
            dd.referenceItemGroups,
            key=lambda ig: _sort_key_int_then_str(ig.orderNumber, ig.oid),
        ):
            for ref_var in sorted(
                ref_ig.variables,
                key=lambda v: _sort_key_int_then_str(v.sequence, v.variableName),
            ):
                _register_var_units(ref_var)

    return ordered_units


def _emit_protocol_and_visits(
    mdv_elem: ET.Element,
    extra_meta: dict[str, Any],
    *,
    protocol_aliases: Sequence[Alias] = (),
    allowed_protocol: bool | None = None,
    allowed_se_oids: set[str] | None = None,
) -> None:
    """Emit Protocol and StudyEventDef elements into MetaDataVersion if present."""
    proto = extra_meta.get("protocol")
    if allowed_protocol is not False and (isinstance(proto, dict) or protocol_aliases):
        proto_elem = ET.SubElement(mdv_elem, f"{{{ODM_NS}}}Protocol")
        if isinstance(proto, dict):
            if proto_desc := proto.get("description"):
                desc_elem = ET.SubElement(proto_elem, f"{{{ODM_NS}}}Description")
                tt_desc = ET.SubElement(
                    desc_elem, f"{{{ODM_NS}}}TranslatedText", {"xml:lang": "en"}
                )
                tt_desc.text = str(proto_desc)
            se_refs = proto.get("studyEventRefs")
            if isinstance(se_refs, list):
                for idx, se_ref in enumerate(se_refs, 1):
                    if not isinstance(se_ref, dict):
                        continue
                    se_oid = str(se_ref.get("studyEventOid") or "").strip()
                    if not se_oid:
                        continue
                    ref_attribs: dict[str, str] = {
                        "StudyEventOID": se_oid,
                        "OrderNumber": str(se_ref.get("orderNumber", idx)),
                        "Mandatory": _format_odm_yes_no(se_ref.get("mandatory"), default="No"),
                    }
                    if cond_oid := se_ref.get("collectionExceptionConditionOid"):
                        ref_attribs["CollectionExceptionConditionOID"] = str(cond_oid)
                    ET.SubElement(proto_elem, f"{{{ODM_NS}}}StudyEventRef", ref_attribs)
        _emit_aliases(proto_elem, protocol_aliases)

    visits = extra_meta.get("visits")
    if isinstance(visits, list):
        for visit in visits:
            if not isinstance(visit, dict):
                continue
            v_oid = str(visit.get("oid") or "").strip()
            if not v_oid:
                continue
            if allowed_se_oids is not None and v_oid not in allowed_se_oids:
                continue
            se_attribs: dict[str, str] = {
                "OID": v_oid,
                "Name": str(visit.get("name") or v_oid),
                "Repeating": _format_odm_yes_no(visit.get("repeating"), default="No"),
                "Type": str(visit.get("type") or "Scheduled"),
            }
            if v_cat := visit.get("category"):
                se_attribs["Category"] = str(v_cat)
            se_elem = ET.SubElement(mdv_elem, f"{{{ODM_NS}}}StudyEventDef", se_attribs)
            if v_desc := visit.get("description"):
                desc_elem = ET.SubElement(se_elem, f"{{{ODM_NS}}}Description")
                tt_desc = ET.SubElement(
                    desc_elem, f"{{{ODM_NS}}}TranslatedText", {"xml:lang": "en"}
                )
                tt_desc.text = str(v_desc)
            v_forms = visit.get("forms")
            if isinstance(v_forms, list):
                for f_idx, vf in enumerate(v_forms, 1):
                    if not isinstance(vf, dict):
                        continue
                    f_oid = str(vf.get("formOid") or "").strip()
                    if not f_oid:
                        continue
                    fr_attribs: dict[str, str] = {
                        "FormOID": f_oid,
                        "OrderNumber": str(vf.get("orderNumber", f_idx)),
                        "Mandatory": _format_odm_yes_no(vf.get("mandatory"), default="No"),
                    }
                    if f_cond := vf.get("collectionExceptionConditionOid"):
                        fr_attribs["CollectionExceptionConditionOID"] = str(f_cond)
                    ET.SubElement(se_elem, f"{{{ODM_NS}}}FormRef", fr_attribs)
            v_aliases = visit.get("aliases")
            if isinstance(v_aliases, list):
                _emit_aliases(se_elem, v_aliases)


def _emit_native_odm_rules(
    mdv_elem: ET.Element,
    scoped_rules: list[tuple[str | None, BusinessLogicRule]],
    target_tag: str,
    seen_oids: set[tuple[str, str]],
    used_cond_oids: set[str],
    *,
    allowed_oids: set[str] | None = None,
) -> None:
    """Emit native ODM ConditionDef or MethodDef elements for ``target_tag``."""
    for _, rule in scoped_rules:
        logic = rule.logic if isinstance(rule.logic, dict) else {}
        odm_elem_type = logic.get("odmElement") or rule.extraAttributes.get("odmElement")
        if odm_elem_type != target_tag or rule.id is None:
            continue
        r_oid = str(rule.id).strip()
        if not r_oid or (target_tag, r_oid) in seen_oids:
            continue
        if allowed_oids is not None and r_oid not in allowed_oids:
            continue
        seen_oids.add((target_tag, r_oid))
        if target_tag == "ConditionDef":
            used_cond_oids.add(r_oid)

        attribs: dict[str, str] = {
            "OID": r_oid,
            "Name": str(rule.name or r_oid),
        }
        if target_tag == "MethodDef":
            m_type = (
                logic.get("methodType") or rule.extraAttributes.get("methodType") or "Computation"
            )
            attribs["Type"] = str(m_type)

        rule_elem = ET.SubElement(mdv_elem, f"{{{ODM_NS}}}{target_tag}", attribs)
        desc = logic.get("description") or rule.extraAttributes.get("description")
        desc_text = str(desc) if desc else str(rule.name or r_oid)
        d_elem = ET.SubElement(rule_elem, f"{{{ODM_NS}}}Description")
        tt_elem = ET.SubElement(d_elem, f"{{{ODM_NS}}}TranslatedText", {"xml:lang": "en"})
        tt_elem.text = desc_text

        exprs = logic.get("formalExpressions")
        if isinstance(exprs, list):
            for expr in exprs:
                if not isinstance(expr, dict):
                    continue
                ctx_raw = expr.get("context")
                ctx_val = (
                    str(ctx_raw).strip()
                    if ctx_raw is not None and str(ctx_raw).strip()
                    else "XPath"
                )
                fe_attribs: dict[str, str] = {"Context": ctx_val}
                fe_elem = ET.SubElement(rule_elem, f"{{{ODM_NS}}}FormalExpression", fe_attribs)
                if body := expr.get("expression"):
                    fe_elem.text = str(body)

        aliases = rule.aliases or logic.get("aliases") or rule.extraAttributes.get("aliases")
        if isinstance(aliases, list):
            _emit_aliases(rule_elem, aliases, default_context="CDISC")


def _emit_formal_rules(
    mdv_elem: ET.Element,
    scoped_rules: list[tuple[str | None, BusinessLogicRule]],
    *,
    allowed_condition_oids: set[str] | None = None,
    allowed_method_oids: set[str] | None = None,
) -> None:
    """Emit ODM ConditionDef (all sources) followed by MethodDef elements."""
    seen_oids: set[tuple[str, str]] = set()
    used_cond_oids: set[str] = set()

    # Pass 1: Standard ODM ConditionDef rules
    _emit_native_odm_rules(
        mdv_elem,
        scoped_rules,
        "ConditionDef",
        seen_oids,
        used_cond_oids,
        allowed_oids=allowed_condition_oids,
    )

    # Pass 2: iMednet / CSV business logic rules (Form, Workflow, Query, Approval, Required, etc.)
    auto_idx = 1
    for container_form, rule in scoped_rules:
        logic = rule.logic if isinstance(rule.logic, dict) else {}
        odm_elem_type = logic.get("odmElement") or rule.extraAttributes.get("odmElement")
        if odm_elem_type in ("ConditionDef", "MethodDef"):
            continue

        candidate_oid = str(rule.id).strip() if rule.id is not None else ""
        if not candidate_oid or candidate_oid in used_cond_oids:
            while f"COND.IMEDNET.{auto_idx}" in used_cond_oids:
                auto_idx += 1
            cond_oid = f"COND.IMEDNET.{auto_idx}"
            auto_idx += 1
        else:
            cond_oid = candidate_oid
        if allowed_condition_oids is not None and cond_oid not in allowed_condition_oids:
            continue
        used_cond_oids.add(cond_oid)

        cond_attribs: dict[str, str] = {
            "OID": cond_oid,
            "Name": str(rule.name or cond_oid),
            f"{{{IMEDNET_NS}}}RuleSource": "imednet",
        }
        if rule.id is not None:
            cond_attribs[f"{{{IMEDNET_NS}}}RuleId"] = str(rule.id)
            cond_attribs[f"{{{IMEDNET_NS}}}RuleIdType"] = (
                "int" if isinstance(rule.id, int) and not isinstance(rule.id, bool) else "str"
            )
        if rule.name is not None:
            cond_attribs[f"{{{IMEDNET_NS}}}RuleName"] = rule.name
        if rule.type is not None:
            cond_attribs[f"{{{IMEDNET_NS}}}RuleType"] = rule.type
        if rule.status is not None:
            cond_attribs[f"{{{IMEDNET_NS}}}Status"] = rule.status
        if rule.form is not None:
            cond_attribs[f"{{{IMEDNET_NS}}}FormKey"] = rule.form
        if container_form is not None:
            cond_attribs[f"{{{IMEDNET_NS}}}ContainerForm"] = container_form
        if rule.sequence is not None:
            cond_attribs[f"{{{IMEDNET_NS}}}Sequence"] = str(rule.sequence)
        if rule.extraAttributes:
            cond_attribs[f"{{{IMEDNET_NS}}}ExtraAttributes"] = json.dumps(
                rule.extraAttributes, sort_keys=True
            )

        cond_elem = ET.SubElement(mdv_elem, f"{{{ODM_NS}}}ConditionDef", cond_attribs)
        d_elem = ET.SubElement(cond_elem, f"{{{ODM_NS}}}Description")
        tt_elem = ET.SubElement(d_elem, f"{{{ODM_NS}}}TranslatedText", {"xml:lang": "en"})
        tt_elem.text = str(rule.name or rule.type or cond_oid)

        if rule.logicRawXml is not None:
            fe_xml = ET.SubElement(
                cond_elem,
                f"{{{ODM_NS}}}FormalExpression",
                {"Context": "imednet:logicRawXml"},
            )
            fe_xml.text = rule.logicRawXml
        if rule.logic is not None:
            fe_json = ET.SubElement(
                cond_elem,
                f"{{{ODM_NS}}}FormalExpression",
                {"Context": "imednet:logicJson"},
            )
            fe_json.text = json.dumps(rule.logic, sort_keys=True)
        if rule.aliases:
            _emit_aliases(cond_elem, rule.aliases)

    # Pass 3: Standard ODM MethodDef rules (always after all ConditionDef elements)
    _emit_native_odm_rules(
        mdv_elem,
        scoped_rules,
        "MethodDef",
        seen_oids,
        used_cond_oids,
        allowed_oids=allowed_method_oids,
    )


def _scan_annotations_into_flag_codelists(
    anns: Sequence[OdmAnnotation],
    flag_codelists: dict[str, list[str]],
    *,
    allow_remove: bool = True,
) -> None:
    """Record referenced ``<Flag>`` CodeList OIDs and coded values from *anns*."""
    for ann in anns:
        if _should_skip_removed_node(ann.transaction_type, allow_remove=allow_remove):
            continue
        for flg in ann.flags:
            bucket = flag_codelists.setdefault(flg.flag_value_codelist_oid, [])
            if flg.flag_value and flg.flag_value not in bucket:
                bucket.append(flg.flag_value)
            if flg.flag_type and flg.flag_type_codelist_oid:
                tbucket = flag_codelists.setdefault(flg.flag_type_codelist_oid, [])
                if flg.flag_type not in tbucket:
                    tbucket.append(flg.flag_type)


def _scan_item_groups_into_archive_defs(
    igs: Sequence[OdmItemGroupData],
    flag_codelists: dict[str, list[str]],
    ref_ig_items: dict[str, set[str]] | None = None,
    *,
    allow_remove: bool = True,
) -> None:
    """Scan ``OdmItemGroupData`` entries for flag codelists and reference item OIDs."""
    for ig in igs:
        if _should_skip_removed_node(ig.transaction_type, allow_remove=allow_remove):
            continue
        _scan_annotations_into_flag_codelists(
            ig.annotations, flag_codelists, allow_remove=allow_remove
        )
        if ref_ig_items is not None:
            ref_ig_items.setdefault(ig.item_group_oid, set())
        for item in ig.items:
            if _should_skip_removed_node(item.transaction_type, allow_remove=allow_remove):
                continue
            _scan_annotations_into_flag_codelists(
                item.annotations, flag_codelists, allow_remove=allow_remove
            )
            if ref_ig_items is not None:
                ref_ig_items[ig.item_group_oid].add(item.item_oid)


def _scan_subject_into_archive_defs(
    subj: OdmSubjectData,
    event_oids: set[str],
    flag_codelists: dict[str, list[str]],
    *,
    allow_remove: bool = True,
) -> None:
    """Scan a single ``OdmSubjectData`` record for referenced StudyEventOIDs and Flag CodeLists."""
    if _should_skip_removed_node(subj.transaction_type, allow_remove=allow_remove):
        return
    _scan_annotations_into_flag_codelists(
        subj.annotations, flag_codelists, allow_remove=allow_remove
    )
    for se in subj.study_events:
        if _should_skip_removed_node(se.transaction_type, allow_remove=allow_remove):
            continue
        event_oids.add(se.study_event_oid)
        _scan_annotations_into_flag_codelists(
            se.annotations, flag_codelists, allow_remove=allow_remove
        )
        for fd in se.forms:
            if _should_skip_removed_node(fd.transaction_type, allow_remove=allow_remove):
                continue
            _scan_annotations_into_flag_codelists(
                fd.annotations, flag_codelists, allow_remove=allow_remove
            )
            _scan_item_groups_into_archive_defs(
                fd.item_groups, flag_codelists, allow_remove=allow_remove
            )
    for fd in subj.forms:
        if _should_skip_removed_node(fd.transaction_type, allow_remove=allow_remove):
            continue
        event_oids.add("SE.UNSCHEDULED")
        _scan_annotations_into_flag_codelists(
            fd.annotations, flag_codelists, allow_remove=allow_remove
        )
        _scan_item_groups_into_archive_defs(
            fd.item_groups, flag_codelists, allow_remove=allow_remove
        )


def _collect_referenced_archive_defs(
    clinical_data: Sequence[OdmClinicalData],
    reference_data: Sequence[OdmReferenceData],
    *,
    allow_remove: bool = True,
) -> tuple[set[str], dict[str, list[str]], dict[str, set[str]]]:
    """Collect StudyEventOIDs, Flag CodeLists, and ReferenceData ItemGroup ItemOIDs."""
    event_oids: set[str] = set()
    flag_codelists: dict[str, list[str]] = {}
    ref_ig_items: dict[str, set[str]] = {}

    for ref in reference_data:
        _scan_annotations_into_flag_codelists(
            ref.annotations, flag_codelists, allow_remove=allow_remove
        )
        _scan_item_groups_into_archive_defs(
            ref.item_groups, flag_codelists, ref_ig_items, allow_remove=allow_remove
        )

    for clin in clinical_data:
        _scan_annotations_into_flag_codelists(
            clin.annotations, flag_codelists, allow_remove=allow_remove
        )
        for subj in clin.subjects:
            _scan_subject_into_archive_defs(
                subj, event_oids, flag_codelists, allow_remove=allow_remove
            )

    return event_oids, flag_codelists, ref_ig_items


_FREE_TEXT_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_FREE_TEXT_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_FREE_TEXT_PHONE_RE = re.compile(
    r"(?<!\w)(?:\+?\d{1,3}[\s.-]?)?(?:\(\d{3}\)|\b\d{3})[\s.-]\d{3}[\s.-]\d{4}\b"
)
_FREE_TEXT_ISO_DATE_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}(?:[T\s]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?\b"
)
_FREE_TEXT_SLASH_DATE_RE = re.compile(r"\b\d{1,2}[/-]\d{1,2}[/-]\d{2,4}\b")
_FREE_TEXT_NAMED_SUBJECT_RE = re.compile(
    r"(?i)\b(patient(?:\s+name)?|subject\s+name)\s*([:=])\s*[A-Z][a-z]+(?:\s+[A-Z][a-z]+){0,2}"
)
_FREE_TEXT_PROSE_PERSON_RE = re.compile(
    r"\b([Pp]atient|[Ss]ubject)\s+"
    r"(?!(?:Key|Id|ID|Identifier|Status|Number|Visit|Data|Record|Report|Reported|Enrolled|Enrollment|Disposition|Consent|Demographics)\b)"
    r"[A-Z][a-z]{1,20}\s+"
    r"(?!(?:Key|Id|ID|Identifier|Status|Number|Visit|Data|Record|Report|Reported|Enrolled|Enrollment|Disposition|Consent|Demographics)\b)"
    r"[A-Z][a-z]{1,20}\b"
)


_CDISC_CACHE_MAXSIZE = 8192


@functools.lru_cache(maxsize=4096)
def _iter_cdisc_identifier_tokens(*identifiers: str | None) -> tuple[str, ...]:
    """Expand prefixed CDISC OIDs (e.g. ``IT.DM.PATNAME``) and raw variable names."""
    tokens: list[str] = []
    seen: set[str] = set()
    for raw in identifiers:
        if not raw or not isinstance(raw, str):
            continue
        stripped = raw.strip()
        if not stripped:
            continue
        if stripped not in seen:
            seen.add(stripped)
            tokens.append(stripped)
        if stripped.startswith(("IT.", "IG.", "CL.")):
            rest = stripped[3:]
            rest_clean = rest.strip()
            if rest_clean and rest_clean not in seen:
                seen.add(rest_clean)
                tokens.append(rest_clean)
            if "." in rest:
                for part in (rest.split(".", 1)[1], rest.rsplit(".", 1)[-1]):
                    part_clean = part.strip()
                    if part_clean and part_clean not in seen:
                        seen.add(part_clean)
                        tokens.append(part_clean)
        elif "." in stripped:
            for part in (stripped.split(".", 1)[1], stripped.rsplit(".", 1)[-1]):
                part_clean = part.strip()
                if part_clean and part_clean not in seen:
                    seen.add(part_clean)
                    tokens.append(part_clean)
    return tuple(tokens)


_TRUTHY_IDENTIFIER_TOKENS: frozenset[str] = frozenset({"y", "yes", "true", "1"})


def _attr_or_key(obj: Any, *names: str) -> Any:
    """Read the first non-None attribute or mapping key from *obj*."""
    if isinstance(obj, Mapping):
        for name in names:
            if name in obj and obj[name] is not None:
                return obj[name]
        return None
    for name in names:
        val = getattr(obj, name, None)
        if val is not None:
            return val
    return None


def _is_truthy_identifier_flag(value: Any) -> bool:
    """Return True when an ODM/CDISC ``identifier`` attribute value is truthy."""
    return value is True or (
        isinstance(value, str) and value.strip().lower() in _TRUTHY_IDENTIFIER_TOKENS
    )


def _collect_cdisc_identifier_phi_keys(
    *,
    data_dictionary: DataDictionary | None = None,
    data_dictionaries: Iterable[DataDictionary] = (),
    variables: Iterable[Any] = (),
) -> set[str]:
    """Collect ``variableName`` and ``itemOID`` PHI keys for identifier-flagged variables."""
    phi_keys: set[str] = set()

    def _record_variable(raw_var: Any) -> None:
        raw_extra = _attr_or_key(raw_var, "extraAttributes", "extra_attributes")
        extra_map = raw_extra if isinstance(raw_extra, Mapping) else None
        ident_flag = _attr_or_key(raw_var, "identifier")
        if ident_flag is None and extra_map is not None:
            ident_flag = extra_map.get("identifier")
        if not _is_truthy_identifier_flag(ident_flag):
            return
        var_name = _attr_or_key(raw_var, "variableName", "variable_name", "name")
        if isinstance(var_name, str) and var_name.strip():
            phi_keys.add(var_name.strip())
        item_oid = _attr_or_key(raw_var, "itemOID", "item_oid", "variableOid", "variable_oid")
        if item_oid is None and extra_map is not None:
            item_oid = extra_map.get("itemOID") or extra_map.get("item_oid")
        if isinstance(item_oid, str) and item_oid.strip():
            phi_keys.add(item_oid.strip())

    dictionaries: list[DataDictionary] = list(data_dictionaries)
    if data_dictionary is not None:
        dictionaries.append(data_dictionary)

    for dd_entry in dictionaries:
        for form_entry in dd_entry.forms:
            for var_entry in form_entry.variables:
                _record_variable(var_entry)
            for ig_entry in form_entry.itemGroups:
                for var_entry in ig_entry.variables:
                    _record_variable(var_entry)
        for ref_ig_entry in dd_entry.referenceItemGroups:
            for var_entry in ref_ig_entry.variables:
                _record_variable(var_entry)

    for raw_var in variables:
        _record_variable(raw_var)

    return phi_keys


def _is_cdisc_identifier_sensitive(
    registry: SensitivityRegistry,
    *identifiers: str | None,
    label: str | None = None,
) -> bool:
    """Return True when any prefixed OID, unwrapped variable name, or label is PHI-sensitive."""
    sync = getattr(registry, "_sync_collapsed_sets", None)
    if callable(sync):
        sync()
    raw_cache = getattr(registry, "_cdisc_cache", None)
    cdisc_cache: dict[tuple[tuple[str | None, ...], str | None], bool] | None = (
        raw_cache if isinstance(raw_cache, dict) else None
    )
    cache_key: tuple[tuple[str | None, ...], str | None] | None = None
    if cdisc_cache is not None:
        cache_key = (identifiers, label)
        cached = cdisc_cache.get(cache_key)
        if cached is not None:
            return cached

    tokens = _iter_cdisc_identifier_tokens(*identifiers)
    if any(registry.is_exempt(tok) for tok in tokens):
        result = False
    elif any(registry.is_sensitive(tok) for tok in tokens):
        result = True
    else:
        result = bool(label and label.strip() and registry.is_sensitive(label))

    if cdisc_cache is not None and cache_key is not None:
        if len(cdisc_cache) >= _CDISC_CACHE_MAXSIZE:
            cdisc_cache.clear()
        cdisc_cache[cache_key] = result
    return result


def _scrub_clinical_free_text(text: str, *, registry: SensitivityRegistry) -> str:
    """Scrub diagnostic key-value pairs plus inline emails, phones, dates, and SSNs."""
    sanitized = sanitize_diagnostic_text(text, registry=registry)
    if registry.is_sensitive("patient_name"):
        sanitized = _FREE_TEXT_NAMED_SUBJECT_RE.sub(rf"\1\2 {MASKED_SENTINEL}", sanitized)
        sanitized = _FREE_TEXT_PROSE_PERSON_RE.sub(rf"\1 {MASKED_SENTINEL}", sanitized)
    if registry.is_sensitive("email"):
        sanitized = _FREE_TEXT_EMAIL_RE.sub(MASKED_SENTINEL, sanitized)
    if registry.is_sensitive("ssn"):
        sanitized = _FREE_TEXT_SSN_RE.sub(MASKED_SENTINEL, sanitized)
    if registry.is_sensitive("phone"):
        sanitized = _FREE_TEXT_PHONE_RE.sub(MASKED_SENTINEL, sanitized)
    if (
        registry.is_sensitive("dob")
        or registry.is_sensitive("date_of_birth")
        or registry.is_sensitive("birth_date")
        or registry.is_sensitive("brthdat")
    ):
        sanitized = _FREE_TEXT_ISO_DATE_RE.sub(MASKED_SENTINEL, sanitized)
        sanitized = _FREE_TEXT_SLASH_DATE_RE.sub(MASKED_SENTINEL, sanitized)
    return sanitized


def _should_skip_removed_node(tx_type: str | None, *, allow_remove: bool) -> bool:
    return not allow_remove and tx_type == "Remove"


def _should_emit_transaction_type(tx_type: str | None, *, allow_remove: bool) -> bool:
    return bool(tx_type) and (tx_type != "Remove" or allow_remove)


_EMIT_NCNAME_CLEAN_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def _allocate_unique_xml_id(raw_id: str, used_xml_ids: set[str]) -> str:
    """Return a unique XML ``xs:ID`` NCName token, appending ``_2``, ``_3``, ... on collision."""
    cleaned = _EMIT_NCNAME_CLEAN_RE.sub("_", raw_id.strip()).strip("_.") or "ID"
    if not cleaned[0].isalpha() and cleaned[0] != "_":
        cleaned = f"ID_{cleaned}"
    candidate = cleaned
    if candidate in used_xml_ids:
        suffix = 2
        while f"{cleaned}_{suffix}" in used_xml_ids:
            suffix += 1
        candidate = f"{cleaned}_{suffix}"
    used_xml_ids.add(candidate)
    return candidate


_AnnotationFingerprint = tuple[int, str | None, str | None, str | None, tuple[OdmFlag, ...]]


def _annotation_fingerprint(ann: OdmAnnotation) -> _AnnotationFingerprint:
    """Return a content fingerprint for matching inline and pooled annotations."""
    return (
        ann.seq_num,
        ann.transaction_type,
        ann.comment,
        ann.sponsor_or_site,
        ann.flags,
    )


@dataclass(slots=True)
class _ContainerIdScope:
    """Per-container XML ``xs:ID`` / ``xs:IDREF`` resolution scope."""

    audit_id_remap: dict[str, str] = field(default_factory=dict)
    sig_id_remap: dict[str, str] = field(default_factory=dict)
    ann_id_remap: dict[str, str] = field(default_factory=dict)
    pool_audit_ids: set[str] = field(default_factory=set)
    pool_sig_ids: set[str] = field(default_factory=set)
    pool_ann_ids: set[str] = field(default_factory=set)
    sensitive_ann_ids: set[str] = field(default_factory=set)
    sensitive_ann_fingerprints: set[_AnnotationFingerprint] = field(default_factory=set)


def _build_audit_record_elem(
    parent: ET.Element,
    audit: OdmAuditRecord,
    *,
    used_xml_ids: set[str],
    preallocated_id: str | None = None,
    id_scope: _ContainerIdScope | None = None,
    mask_phi: bool,
    registry: SensitivityRegistry,
) -> ET.Element:
    attribs: dict[str, str] = {}
    if audit.edit_point:
        attribs["EditPoint"] = audit.edit_point
    if audit.used_imputation_method:
        attribs["UsedImputationMethod"] = audit.used_imputation_method
    if preallocated_id:
        used_xml_ids.add(preallocated_id)
        attribs["ID"] = preallocated_id
    elif audit.id:
        resolved_id = _allocate_unique_xml_id(audit.id, used_xml_ids)
        attribs["ID"] = resolved_id
        if id_scope is not None and (
            not id_scope.pool_audit_ids or audit.id not in id_scope.pool_audit_ids
        ):
            id_scope.audit_id_remap[audit.id] = resolved_id

    ar_elem = ET.SubElement(parent, f"{{{ODM_NS}}}AuditRecord", attribs)
    ET.SubElement(ar_elem, f"{{{ODM_NS}}}UserRef", {"UserOID": audit.user_oid})
    ET.SubElement(ar_elem, f"{{{ODM_NS}}}LocationRef", {"LocationOID": audit.location_oid})
    dt_elem = ET.SubElement(ar_elem, f"{{{ODM_NS}}}DateTimeStamp")
    dt_elem.text = audit.datetime_stamp
    if audit.reason_for_change is not None and audit.reason_for_change != "":
        rfc_elem = ET.SubElement(ar_elem, f"{{{ODM_NS}}}ReasonForChange")
        rfc_elem.text = (
            _scrub_clinical_free_text(audit.reason_for_change, registry=registry)
            if mask_phi
            else audit.reason_for_change
        )
    if audit.source_id is not None and audit.source_id != "":
        sid_elem = ET.SubElement(ar_elem, f"{{{ODM_NS}}}SourceID")
        sid_elem.text = audit.source_id
    return ar_elem


def _build_signature_elem(
    parent: ET.Element,
    sig: OdmSignature,
    *,
    used_xml_ids: set[str],
    preallocated_id: str | None = None,
    id_scope: _ContainerIdScope | None = None,
) -> ET.Element:
    attribs: dict[str, str] = {}
    if preallocated_id:
        used_xml_ids.add(preallocated_id)
        attribs["ID"] = preallocated_id
    elif sig.id:
        resolved_id = _allocate_unique_xml_id(sig.id, used_xml_ids)
        attribs["ID"] = resolved_id
        if id_scope is not None and (
            not id_scope.pool_sig_ids or sig.id not in id_scope.pool_sig_ids
        ):
            id_scope.sig_id_remap[sig.id] = resolved_id

    sig_elem = ET.SubElement(parent, f"{{{ODM_NS}}}Signature", attribs)
    ET.SubElement(sig_elem, f"{{{ODM_NS}}}UserRef", {"UserOID": sig.user_oid})
    ET.SubElement(sig_elem, f"{{{ODM_NS}}}LocationRef", {"LocationOID": sig.location_oid})
    ET.SubElement(sig_elem, f"{{{ODM_NS}}}SignatureRef", {"SignatureOID": sig.signature_oid})
    dt_elem = ET.SubElement(sig_elem, f"{{{ODM_NS}}}DateTimeStamp")
    dt_elem.text = sig.datetime_stamp
    if sig.crypto_binding_manifest is not None and sig.crypto_binding_manifest != "":
        cbm_elem = ET.SubElement(sig_elem, f"{{{ODM_NS}}}CryptoBindingManifest")
        cbm_elem.text = sig.crypto_binding_manifest
    return sig_elem


def _resolve_signature_id_attr(
    sig_id: str | None,
    inline_sig: OdmSignature | None,
    *,
    used_xml_ids: set[str],
    id_scope: _ContainerIdScope | None = None,
) -> tuple[str | None, str | None]:
    """Pre-allocate inline Signature/@ID if needed and resolve @SignatureID IDREF."""
    inline_sig_id: str | None = None
    if inline_sig is not None and inline_sig.id:
        inline_sig_id = _allocate_unique_xml_id(inline_sig.id, used_xml_ids)
        if id_scope is not None and (
            not id_scope.pool_sig_ids or inline_sig.id not in id_scope.pool_sig_ids
        ):
            id_scope.sig_id_remap[inline_sig.id] = inline_sig_id

    resolved_sig_ref: str | None = None
    if sig_id:
        if inline_sig is not None and inline_sig.id == sig_id and inline_sig_id:
            candidate = inline_sig_id
        elif id_scope is not None and sig_id in id_scope.sig_id_remap:
            candidate = id_scope.sig_id_remap[sig_id]
        else:
            candidate = sig_id
        if candidate in used_xml_ids:
            resolved_sig_ref = candidate
    return inline_sig_id, resolved_sig_ref


def _build_annotation_elem(
    parent: ET.Element,
    ann: OdmAnnotation,
    *,
    used_xml_ids: set[str],
    preallocated_id: str | None = None,
    id_scope: _ContainerIdScope | None = None,
    allow_remove: bool = True,
    mask_phi: bool,
    mask_comment: bool = False,
    registry: SensitivityRegistry,
) -> ET.Element | None:
    if _should_skip_removed_node(ann.transaction_type, allow_remove=allow_remove):
        return None
    attribs: dict[str, str] = {"SeqNum": str(ann.seq_num)}
    if (
        _should_emit_transaction_type(ann.transaction_type, allow_remove=allow_remove)
        and ann.transaction_type
    ):
        attribs["TransactionType"] = ann.transaction_type
    if preallocated_id:
        used_xml_ids.add(preallocated_id)
        attribs["ID"] = preallocated_id
    elif ann.id:
        resolved_id = _allocate_unique_xml_id(ann.id, used_xml_ids)
        attribs["ID"] = resolved_id
        if id_scope is not None and (
            not id_scope.pool_ann_ids or ann.id not in id_scope.pool_ann_ids
        ):
            id_scope.ann_id_remap[ann.id] = resolved_id

    ann_elem = ET.SubElement(parent, f"{{{ODM_NS}}}Annotation", attribs)
    if ann.comment is not None:
        c_attribs: dict[str, str] = {}
        if ann.sponsor_or_site:
            c_attribs["SponsorOrSite"] = ann.sponsor_or_site
        c_elem = ET.SubElement(ann_elem, f"{{{ODM_NS}}}Comment", c_attribs)
        if mask_phi and mask_comment:
            c_elem.text = MASKED_SENTINEL
        elif mask_phi:
            c_elem.text = _scrub_clinical_free_text(ann.comment, registry=registry)
        else:
            c_elem.text = ann.comment
    for flg in ann.flags:
        f_elem = ET.SubElement(ann_elem, f"{{{ODM_NS}}}Flag")
        fv_elem = ET.SubElement(
            f_elem,
            f"{{{ODM_NS}}}FlagValue",
            {"CodeListOID": flg.flag_value_codelist_oid},
        )
        fv_elem.text = flg.flag_value
        if flg.flag_type and flg.flag_type_codelist_oid:
            ft_elem = ET.SubElement(
                f_elem,
                f"{{{ODM_NS}}}FlagType",
                {"CodeListOID": flg.flag_type_codelist_oid},
            )
            ft_elem.text = flg.flag_type
    return ann_elem


def _build_item_data_elem(
    parent: ET.Element,
    item: OdmItemData,
    *,
    item_meta_by_oid: dict[str, tuple[str, str | None]],
    used_xml_ids: set[str],
    id_scope: _ContainerIdScope | None = None,
    sensitive_oid_cache: dict[str, bool] | None = None,
    allow_remove: bool = True,
    mask_phi: bool,
    registry: SensitivityRegistry,
) -> ET.Element | None:
    if _should_skip_removed_node(item.transaction_type, allow_remove=allow_remove):
        return None
    attribs: dict[str, str] = {"ItemOID": item.item_oid}
    if (
        _should_emit_transaction_type(item.transaction_type, allow_remove=allow_remove)
        and item.transaction_type
    ):
        attribs["TransactionType"] = item.transaction_type

    if not mask_phi:
        is_sensitive_item = False
    elif sensitive_oid_cache is not None and item.item_oid in sensitive_oid_cache:
        is_sensitive_item = sensitive_oid_cache[item.item_oid]
    else:
        var_name, var_label = item_meta_by_oid.get(item.item_oid, (item.item_oid, None))
        is_sensitive_item = _is_cdisc_identifier_sensitive(
            registry, item.item_oid, var_name, label=var_label
        )
        if sensitive_oid_cache is not None:
            sensitive_oid_cache[item.item_oid] = is_sensitive_item
    raw_val = item.value
    if is_sensitive_item and raw_val is not None and not item.is_null:
        raw_val = MASKED_SENTINEL

    if item.is_null or raw_val is None:
        attribs["IsNull"] = "Yes"
    else:
        attribs["Value"] = raw_val

    inline_ar_id: str | None = None
    if item.audit_record is not None and item.audit_record.id:
        inline_ar_id = _allocate_unique_xml_id(item.audit_record.id, used_xml_ids)
        if id_scope is not None and (
            not id_scope.pool_audit_ids or item.audit_record.id not in id_scope.pool_audit_ids
        ):
            id_scope.audit_id_remap[item.audit_record.id] = inline_ar_id

    inline_sig_id, resolved_sig_ref = _resolve_signature_id_attr(
        item.signature_id,
        item.signature,
        used_xml_ids=used_xml_ids,
        id_scope=id_scope,
    )

    active_inline_anns = [
        ann
        for ann in item.annotations
        if not _should_skip_removed_node(ann.transaction_type, allow_remove=allow_remove)
    ]
    inline_ann_ids: list[str | None] = []
    local_ann_map: dict[str, str] = {}
    for ann in active_inline_anns:
        if ann.id:
            res_ann_id = _allocate_unique_xml_id(ann.id, used_xml_ids)
            inline_ann_ids.append(res_ann_id)
            local_ann_map[ann.id] = res_ann_id
            if id_scope is not None and (
                not id_scope.pool_ann_ids or ann.id not in id_scope.pool_ann_ids
            ):
                id_scope.ann_id_remap[ann.id] = res_ann_id
        else:
            inline_ann_ids.append(None)

    if item.audit_record_id:
        if (
            item.audit_record is not None
            and item.audit_record.id == item.audit_record_id
            and inline_ar_id
        ):
            resolved_ar_ref = inline_ar_id
        elif id_scope is not None and item.audit_record_id in id_scope.audit_id_remap:
            resolved_ar_ref = id_scope.audit_id_remap[item.audit_record_id]
        else:
            resolved_ar_ref = item.audit_record_id
        if resolved_ar_ref in used_xml_ids:
            attribs["AuditRecordID"] = resolved_ar_ref

    if resolved_sig_ref:
        attribs["SignatureID"] = resolved_sig_ref

    if is_sensitive_item and id_scope is not None:
        for ann, pre_ann_id in zip(active_inline_anns, inline_ann_ids, strict=True):
            id_scope.sensitive_ann_fingerprints.add(_annotation_fingerprint(ann))
            if pre_ann_id:
                id_scope.sensitive_ann_ids.add(pre_ann_id)
            if ann.id:
                remapped_id = id_scope.ann_id_remap.get(ann.id, ann.id)
                if remapped_id in used_xml_ids:
                    id_scope.sensitive_ann_ids.add(remapped_id)

    if item.annotation_id:
        if item.annotation_id in local_ann_map:
            resolved_ann_ref = local_ann_map[item.annotation_id]
        elif id_scope is not None and item.annotation_id in id_scope.ann_id_remap:
            resolved_ann_ref = id_scope.ann_id_remap[item.annotation_id]
        else:
            resolved_ann_ref = item.annotation_id
        if resolved_ann_ref in used_xml_ids:
            attribs["AnnotationID"] = resolved_ann_ref
            if is_sensitive_item and id_scope is not None:
                id_scope.sensitive_ann_ids.add(resolved_ann_ref)

    id_elem = ET.SubElement(parent, f"{{{ODM_NS}}}ItemData", attribs)
    if item.audit_record is not None:
        _build_audit_record_elem(
            id_elem,
            item.audit_record,
            used_xml_ids=used_xml_ids,
            preallocated_id=inline_ar_id,
            id_scope=id_scope,
            mask_phi=mask_phi,
            registry=registry,
        )
    if item.signature is not None:
        _build_signature_elem(
            id_elem,
            item.signature,
            used_xml_ids=used_xml_ids,
            preallocated_id=inline_sig_id,
            id_scope=id_scope,
        )
    if item.measurement_unit_oid:
        ET.SubElement(
            id_elem,
            f"{{{ODM_NS}}}MeasurementUnitRef",
            {"MeasurementUnitOID": item.measurement_unit_oid},
        )
    for ann, pre_ann_id in zip(active_inline_anns, inline_ann_ids, strict=True):
        _build_annotation_elem(
            id_elem,
            ann,
            used_xml_ids=used_xml_ids,
            preallocated_id=pre_ann_id,
            id_scope=id_scope,
            allow_remove=allow_remove,
            mask_phi=mask_phi,
            mask_comment=is_sensitive_item,
            registry=registry,
        )
    return id_elem


def _build_item_group_data_elem(
    parent: ET.Element,
    ig: OdmItemGroupData,
    *,
    item_meta_by_oid: dict[str, tuple[str, str | None]],
    used_xml_ids: set[str],
    id_scope: _ContainerIdScope | None = None,
    sensitive_oid_cache: dict[str, bool] | None = None,
    allow_remove: bool = True,
    mask_phi: bool,
    registry: SensitivityRegistry,
) -> ET.Element | None:
    if _should_skip_removed_node(ig.transaction_type, allow_remove=allow_remove):
        return None
    attribs: dict[str, str] = {"ItemGroupOID": ig.item_group_oid}
    if ig.item_group_repeat_key is not None:
        attribs["ItemGroupRepeatKey"] = ig.item_group_repeat_key
    if (
        _should_emit_transaction_type(ig.transaction_type, allow_remove=allow_remove)
        and ig.transaction_type
    ):
        attribs["TransactionType"] = ig.transaction_type
    inline_sig_id, resolved_sig_ref = _resolve_signature_id_attr(
        ig.signature_id,
        ig.signature,
        used_xml_ids=used_xml_ids,
        id_scope=id_scope,
    )
    if resolved_sig_ref:
        attribs["SignatureID"] = resolved_sig_ref
    ig_elem = ET.SubElement(parent, f"{{{ODM_NS}}}ItemGroupData", attribs)
    if ig.audit_record is not None:
        _build_audit_record_elem(
            ig_elem,
            ig.audit_record,
            used_xml_ids=used_xml_ids,
            id_scope=id_scope,
            mask_phi=mask_phi,
            registry=registry,
        )
    if ig.signature is not None:
        _build_signature_elem(
            ig_elem,
            ig.signature,
            used_xml_ids=used_xml_ids,
            preallocated_id=inline_sig_id,
            id_scope=id_scope,
        )
    for ann in ig.annotations:
        _build_annotation_elem(
            ig_elem,
            ann,
            used_xml_ids=used_xml_ids,
            id_scope=id_scope,
            allow_remove=allow_remove,
            mask_phi=mask_phi,
            registry=registry,
        )
    for item in ig.items:
        _build_item_data_elem(
            ig_elem,
            item,
            item_meta_by_oid=item_meta_by_oid,
            used_xml_ids=used_xml_ids,
            id_scope=id_scope,
            sensitive_oid_cache=sensitive_oid_cache,
            allow_remove=allow_remove,
            mask_phi=mask_phi,
            registry=registry,
        )
    return ig_elem


def _build_form_data_elem(
    parent: ET.Element,
    fd: OdmFormData,
    *,
    item_meta_by_oid: dict[str, tuple[str, str | None]],
    used_xml_ids: set[str],
    id_scope: _ContainerIdScope | None = None,
    sensitive_oid_cache: dict[str, bool] | None = None,
    allow_remove: bool = True,
    mask_phi: bool,
    registry: SensitivityRegistry,
) -> ET.Element | None:
    if _should_skip_removed_node(fd.transaction_type, allow_remove=allow_remove):
        return None
    attribs: dict[str, str] = {"FormOID": fd.form_oid}
    if fd.form_repeat_key is not None:
        attribs["FormRepeatKey"] = fd.form_repeat_key
    if (
        _should_emit_transaction_type(fd.transaction_type, allow_remove=allow_remove)
        and fd.transaction_type
    ):
        attribs["TransactionType"] = fd.transaction_type
    inline_sig_id, resolved_sig_ref = _resolve_signature_id_attr(
        fd.signature_id,
        fd.signature,
        used_xml_ids=used_xml_ids,
        id_scope=id_scope,
    )
    if resolved_sig_ref:
        attribs["SignatureID"] = resolved_sig_ref
    fd_elem = ET.SubElement(parent, f"{{{ODM_NS}}}FormData", attribs)
    if fd.audit_record is not None:
        _build_audit_record_elem(
            fd_elem,
            fd.audit_record,
            used_xml_ids=used_xml_ids,
            id_scope=id_scope,
            mask_phi=mask_phi,
            registry=registry,
        )
    if fd.signature is not None:
        _build_signature_elem(
            fd_elem,
            fd.signature,
            used_xml_ids=used_xml_ids,
            preallocated_id=inline_sig_id,
            id_scope=id_scope,
        )
    for ann in fd.annotations:
        _build_annotation_elem(
            fd_elem,
            ann,
            used_xml_ids=used_xml_ids,
            id_scope=id_scope,
            allow_remove=allow_remove,
            mask_phi=mask_phi,
            registry=registry,
        )
    for ig in fd.item_groups:
        _build_item_group_data_elem(
            fd_elem,
            ig,
            item_meta_by_oid=item_meta_by_oid,
            used_xml_ids=used_xml_ids,
            id_scope=id_scope,
            sensitive_oid_cache=sensitive_oid_cache,
            allow_remove=allow_remove,
            mask_phi=mask_phi,
            registry=registry,
        )
    return fd_elem


def _build_subject_data_elem(
    subj: OdmSubjectData,
    *,
    item_meta_by_oid: dict[str, tuple[str, str | None]],
    used_xml_ids: set[str],
    id_scope: _ContainerIdScope | None = None,
    sensitive_oid_cache: dict[str, bool] | None = None,
    allow_remove: bool = True,
    mask_phi: bool,
    registry: SensitivityRegistry,
) -> ET.Element | None:
    if _should_skip_removed_node(subj.transaction_type, allow_remove=allow_remove):
        return None
    attribs: dict[str, str] = {"SubjectKey": subj.subject_key}
    if (
        _should_emit_transaction_type(subj.transaction_type, allow_remove=allow_remove)
        and subj.transaction_type
    ):
        attribs["TransactionType"] = subj.transaction_type
    inline_subj_sig_id, resolved_subj_sig_ref = _resolve_signature_id_attr(
        subj.signature_id,
        subj.signature,
        used_xml_ids=used_xml_ids,
        id_scope=id_scope,
    )
    if resolved_subj_sig_ref:
        attribs["SignatureID"] = resolved_subj_sig_ref
    subj_elem = ET.Element(f"{{{ODM_NS}}}SubjectData", attribs)
    if subj.audit_record is not None:
        _build_audit_record_elem(
            subj_elem,
            subj.audit_record,
            used_xml_ids=used_xml_ids,
            id_scope=id_scope,
            mask_phi=mask_phi,
            registry=registry,
        )
    if subj.signature is not None:
        _build_signature_elem(
            subj_elem,
            subj.signature,
            used_xml_ids=used_xml_ids,
            preallocated_id=inline_subj_sig_id,
            id_scope=id_scope,
        )
    if subj.investigator_user_oid:
        ET.SubElement(
            subj_elem,
            f"{{{ODM_NS}}}InvestigatorRef",
            {"UserOID": subj.investigator_user_oid},
        )
    if subj.site_location_oid:
        ET.SubElement(
            subj_elem,
            f"{{{ODM_NS}}}SiteRef",
            {"LocationOID": subj.site_location_oid},
        )
    for ann in subj.annotations:
        _build_annotation_elem(
            subj_elem,
            ann,
            used_xml_ids=used_xml_ids,
            id_scope=id_scope,
            allow_remove=allow_remove,
            mask_phi=mask_phi,
            registry=registry,
        )
    unscheduled_se_elem: ET.Element | None = None
    for se in subj.study_events:
        if _should_skip_removed_node(se.transaction_type, allow_remove=allow_remove):
            continue
        se_attribs: dict[str, str] = {"StudyEventOID": se.study_event_oid}
        if se.study_event_repeat_key is not None:
            se_attribs["StudyEventRepeatKey"] = se.study_event_repeat_key
        if (
            _should_emit_transaction_type(se.transaction_type, allow_remove=allow_remove)
            and se.transaction_type
        ):
            se_attribs["TransactionType"] = se.transaction_type
        inline_se_sig_id, resolved_se_sig_ref = _resolve_signature_id_attr(
            se.signature_id,
            se.signature,
            used_xml_ids=used_xml_ids,
            id_scope=id_scope,
        )
        if resolved_se_sig_ref:
            se_attribs["SignatureID"] = resolved_se_sig_ref
        se_elem = ET.SubElement(subj_elem, f"{{{ODM_NS}}}StudyEventData", se_attribs)
        if (
            se.study_event_oid == "SE.UNSCHEDULED"
            and se.study_event_repeat_key is None
            and unscheduled_se_elem is None
        ):
            unscheduled_se_elem = se_elem
        if se.audit_record is not None:
            _build_audit_record_elem(
                se_elem,
                se.audit_record,
                used_xml_ids=used_xml_ids,
                id_scope=id_scope,
                mask_phi=mask_phi,
                registry=registry,
            )
        if se.signature is not None:
            _build_signature_elem(
                se_elem,
                se.signature,
                used_xml_ids=used_xml_ids,
                preallocated_id=inline_se_sig_id,
                id_scope=id_scope,
            )
        for ann in se.annotations:
            _build_annotation_elem(
                se_elem,
                ann,
                used_xml_ids=used_xml_ids,
                id_scope=id_scope,
                allow_remove=allow_remove,
                mask_phi=mask_phi,
                registry=registry,
            )
        for fd in se.forms:
            _build_form_data_elem(
                se_elem,
                fd,
                item_meta_by_oid=item_meta_by_oid,
                used_xml_ids=used_xml_ids,
                id_scope=id_scope,
                sensitive_oid_cache=sensitive_oid_cache,
                allow_remove=allow_remove,
                mask_phi=mask_phi,
                registry=registry,
            )
    active_unscheduled_forms = [
        fd
        for fd in subj.forms
        if not _should_skip_removed_node(fd.transaction_type, allow_remove=allow_remove)
    ]
    if active_unscheduled_forms:
        if unscheduled_se_elem is None:
            unscheduled_se_elem = ET.SubElement(
                subj_elem,
                f"{{{ODM_NS}}}StudyEventData",
                {"StudyEventOID": "SE.UNSCHEDULED"},
            )
        for fd in active_unscheduled_forms:
            _build_form_data_elem(
                unscheduled_se_elem,
                fd,
                item_meta_by_oid=item_meta_by_oid,
                used_xml_ids=used_xml_ids,
                id_scope=id_scope,
                sensitive_oid_cache=sensitive_oid_cache,
                allow_remove=allow_remove,
                mask_phi=mask_phi,
                registry=registry,
            )
    return subj_elem


def _build_admin_data_elem(
    admin: OdmAdminData,
    *,
    default_study_oid: str,
    default_mdv_oid: str,
    mask_phi: bool,
    registry: SensitivityRegistry,
) -> ET.Element:
    attribs: dict[str, str] = {}
    if admin.study_oid:
        attribs["StudyOID"] = admin.study_oid
    admin_elem = ET.Element(f"{{{ODM_NS}}}AdminData", attribs)

    for user in sorted(admin.users, key=lambda u: u.oid):
        u_attribs: dict[str, str] = {"OID": user.oid}
        if user.user_type:
            u_attribs["UserType"] = user.user_type
        u_elem = ET.SubElement(admin_elem, f"{{{ODM_NS}}}User", u_attribs)
        if user.login_name:
            ln = ET.SubElement(u_elem, f"{{{ODM_NS}}}LoginName")
            ln.text = user.login_name
        if user.display_name:
            dn = ET.SubElement(u_elem, f"{{{ODM_NS}}}DisplayName")
            dn.text = user.display_name
        if user.full_name:
            fn = ET.SubElement(u_elem, f"{{{ODM_NS}}}FullName")
            fn.text = user.full_name
        if user.first_name:
            first_el = ET.SubElement(u_elem, f"{{{ODM_NS}}}FirstName")
            first_el.text = user.first_name
        if user.last_name:
            last_el = ET.SubElement(u_elem, f"{{{ODM_NS}}}LastName")
            last_el.text = user.last_name
        if user.organization:
            org_el = ET.SubElement(u_elem, f"{{{ODM_NS}}}Organization")
            org_el.text = user.organization
        if user.email:
            em_el = ET.SubElement(u_elem, f"{{{ODM_NS}}}Email")
            em_el.text = (
                MASKED_SENTINEL if (mask_phi and registry.is_sensitive("email")) else user.email
            )
        if user.phone:
            ph_el = ET.SubElement(u_elem, f"{{{ODM_NS}}}Phone")
            ph_el.text = (
                MASKED_SENTINEL if (mask_phi and registry.is_sensitive("phone")) else user.phone
            )
        for loc_oid in user.location_refs:
            ET.SubElement(u_elem, f"{{{ODM_NS}}}LocationRef", {"LocationOID": loc_oid})

    for loc in sorted(admin.locations, key=lambda item: item.oid):
        loc_attribs: dict[str, str] = {"OID": loc.oid, "Name": loc.name}
        if loc.location_type:
            loc_attribs["LocationType"] = loc.location_type
        loc_elem = ET.SubElement(admin_elem, f"{{{ODM_NS}}}Location", loc_attribs)
        mdv_refs = loc.metadata_version_refs
        if mdv_refs:
            for ref in mdv_refs:
                ET.SubElement(
                    loc_elem,
                    f"{{{ODM_NS}}}MetaDataVersionRef",
                    {
                        "StudyOID": ref.study_oid,
                        "MetaDataVersionOID": ref.metadata_version_oid,
                        "EffectiveDate": ref.effective_date,
                    },
                )
        else:
            ET.SubElement(
                loc_elem,
                f"{{{ODM_NS}}}MetaDataVersionRef",
                {
                    "StudyOID": admin.study_oid or default_study_oid,
                    "MetaDataVersionOID": default_mdv_oid,
                    "EffectiveDate": "1970-01-01",
                },
            )

    for sig_def in admin.signature_defs:
        sd_attribs: dict[str, str] = {"OID": sig_def.oid}
        if sig_def.methodology:
            sd_attribs["Methodology"] = sig_def.methodology
        sd_elem = ET.SubElement(admin_elem, f"{{{ODM_NS}}}SignatureDef", sd_attribs)
        meaning_el = ET.SubElement(sd_elem, f"{{{ODM_NS}}}Meaning")
        meaning_el.text = sig_def.meaning
        legal_el = ET.SubElement(sd_elem, f"{{{ODM_NS}}}LegalReason")
        legal_el.text = sig_def.legal_reason

    return admin_elem


def _build_reference_data_elem(
    ref: OdmReferenceData,
    *,
    item_meta_by_oid: dict[str, tuple[str, str | None]],
    used_xml_ids: set[str],
    preallocated_ar_ids: Sequence[str | None] = (),
    preallocated_sig_ids: Sequence[str | None] = (),
    preallocated_ann_ids: Sequence[str | None] = (),
    id_scope: _ContainerIdScope | None = None,
    sensitive_oid_cache: dict[str, bool] | None = None,
    allow_remove: bool = True,
    mask_phi: bool,
    registry: SensitivityRegistry,
) -> ET.Element:
    ref_elem = ET.Element(
        f"{{{ODM_NS}}}ReferenceData",
        {
            "StudyOID": ref.study_oid,
            "MetaDataVersionOID": ref.metadata_version_oid,
        },
    )
    active_scope = id_scope if id_scope is not None else _ContainerIdScope()
    for ig in ref.item_groups:
        _build_item_group_data_elem(
            ref_elem,
            ig,
            item_meta_by_oid=item_meta_by_oid,
            used_xml_ids=used_xml_ids,
            id_scope=active_scope,
            sensitive_oid_cache=sensitive_oid_cache,
            allow_remove=allow_remove,
            mask_phi=mask_phi,
            registry=registry,
        )
    if ref.audit_records:
        ars_elem = ET.SubElement(ref_elem, f"{{{ODM_NS}}}AuditRecords")
        for ar, pre_ar_id in zip(
            ref.audit_records,
            preallocated_ar_ids or [None] * len(ref.audit_records),
            strict=True,
        ):
            _build_audit_record_elem(
                ars_elem,
                ar,
                used_xml_ids=used_xml_ids,
                preallocated_id=pre_ar_id,
                mask_phi=mask_phi,
                registry=registry,
            )
    if ref.signatures:
        sigs_elem = ET.SubElement(ref_elem, f"{{{ODM_NS}}}Signatures")
        for sig, pre_sig_id in zip(
            ref.signatures,
            preallocated_sig_ids or [None] * len(ref.signatures),
            strict=True,
        ):
            _build_signature_elem(
                sigs_elem,
                sig,
                used_xml_ids=used_xml_ids,
                preallocated_id=pre_sig_id,
            )
    active_ref_anns = [
        (ann, pre_ann_id)
        for ann, pre_ann_id in zip(
            ref.annotations,
            preallocated_ann_ids or [None] * len(ref.annotations),
            strict=True,
        )
        if not _should_skip_removed_node(ann.transaction_type, allow_remove=allow_remove)
    ]
    if active_ref_anns:
        anns_elem = ET.SubElement(ref_elem, f"{{{ODM_NS}}}Annotations")
        for ann, pre_ann_id in active_ref_anns:
            ann_lookup_id = pre_ann_id if pre_ann_id is not None else ann.id
            _build_annotation_elem(
                anns_elem,
                ann,
                used_xml_ids=used_xml_ids,
                preallocated_id=pre_ann_id,
                allow_remove=allow_remove,
                mask_phi=mask_phi,
                mask_comment=bool(
                    (ann_lookup_id and ann_lookup_id in active_scope.sensitive_ann_ids)
                    or _annotation_fingerprint(ann) in active_scope.sensitive_ann_fingerprints
                ),
                registry=registry,
            )
    return ref_elem


def _emit_codelist_choices(cl_elem: ET.Element, choices: Sequence[Choice]) -> None:
    """Emit sorted ``<CodeListItem>`` / ``<EnumeratedItem>`` children onto *cl_elem*."""
    sorted_choices = sorted(
        choices, key=lambda c: _sort_key_int_then_str(c.position, c.choiceValue)
    )
    for c_idx, choice in enumerate(sorted_choices, 1):
        pos_str = str(choice.position if choice.position is not None else c_idx)
        item_attribs: dict[str, str] = {
            "CodedValue": choice.choiceValue,
            "OrderNumber": pos_str,
        }
        if choice.rank is not None:
            item_attribs["Rank"] = _format_odm_decimal(choice.rank)
        if choice.choiceText == choice.choiceValue:
            enum_child = ET.SubElement(
                cl_elem,
                f"{{{ODM_NS}}}EnumeratedItem",
                item_attribs,
            )
            _emit_aliases(enum_child, choice.aliases)
        else:
            item_child = ET.SubElement(
                cl_elem,
                f"{{{ODM_NS}}}CodeListItem",
                item_attribs,
            )
            decode_elem = ET.SubElement(item_child, f"{{{ODM_NS}}}Decode")
            tt_child = ET.SubElement(decode_elem, f"{{{ODM_NS}}}TranslatedText", {"xml:lang": "en"})
            tt_child.text = choice.choiceText
            _emit_aliases(item_child, choice.aliases)


def _emit_item_ref_elem(
    ig_elem: ET.Element,
    var: Variable,
    item_oid: str,
    fallback_order: int,
    referenced_role_codelists: dict[str, list[str]],
) -> None:
    """Emit a single ``<ItemRef>`` element onto *ig_elem*."""
    req_str = str(var.required).strip() if var.required is not None else ""
    req_lower = req_str.lower()
    is_yes = req_lower in ("yes", "y", "true", "1")
    is_no = req_lower in ("no", "n", "false", "0", "")
    item_ref_attribs: dict[str, str] = {
        "ItemOID": item_oid,
        "OrderNumber": str(var.sequence if var.sequence is not None else fallback_order),
        "Mandatory": "Yes" if is_yes else "No",
    }
    if (key_seq := var.extraAttributes.get("keySequence")) is not None and str(key_seq).strip():
        ks_str = str(key_seq).strip()
        if ks_str.isascii() and ks_str.isdigit():
            item_ref_attribs["KeySequence"] = ks_str
    if (method_oid := var.extraAttributes.get("methodOid")) and str(method_oid).strip():
        item_ref_attribs["MethodOID"] = str(method_oid).strip()
    role_val = var.extraAttributes.get("Role") or var.extraAttributes.get("role")
    if role_val is not None and str(role_val).strip():
        item_ref_attribs["Role"] = str(role_val).strip()
    role_cl_oid = var.extraAttributes.get("RoleCodeListOID") or var.extraAttributes.get(
        "roleCodeListOid"
    )
    if role_cl_oid is not None and str(role_cl_oid).strip():
        clean_role_cl = str(role_cl_oid).strip()
        item_ref_attribs["RoleCodeListOID"] = clean_role_cl
        role_bucket = referenced_role_codelists.setdefault(clean_role_cl, [])
        if role_val is not None and str(role_val).strip():
            clean_role = str(role_val).strip()
            if clean_role not in role_bucket:
                role_bucket.append(clean_role)
    if (cond_oid := var.extraAttributes.get("collectionExceptionConditionOid")) and str(
        cond_oid
    ).strip():
        item_ref_attribs["CollectionExceptionConditionOID"] = str(cond_oid).strip()
    if req_str and not is_yes and not is_no:
        item_ref_attribs[f"{{{IMEDNET_NS}}}RequiredPolicy"] = req_str

    ET.SubElement(ig_elem, f"{{{ODM_NS}}}ItemRef", item_ref_attribs)


def _append_meta_data_version_elem(
    study_elem: ET.Element,
    mdv: OdmMetaDataVersion,
    *,
    extra_event_oids: set[str],
    extra_flag_codelists: dict[str, list[str]],
    extra_ref_ig_items: dict[str, set[str]],
) -> dict[str, tuple[str, str | None]]:
    """Append a single ``<MetaDataVersion>`` element to *study_elem* and return ItemOID metadata."""
    datadict = mdv.data_dictionary
    sorted_forms = sorted(datadict.forms, key=lambda f: f.formKey or "")

    mdv_attribs: dict[str, str] = {"OID": mdv.oid, "Name": mdv.name}
    if mdv.description:
        mdv_attribs["Description"] = mdv.description
    mdv_elem = ET.SubElement(
        study_elem,
        f"{{{ODM_NS}}}MetaDataVersion",
        mdv_attribs,
    )

    local_defs_raw = (
        datadict.metadata.extraAttributes.get("odmLocalDefinitions")
        if mdv.include is not None
        else None
    )
    local_defs = local_defs_raw if isinstance(local_defs_raw, dict) else None
    if mdv.include is not None:
        ET.SubElement(
            mdv_elem,
            f"{{{ODM_NS}}}Include",
            {
                "StudyOID": mdv.include.study_oid,
                "MetaDataVersionOID": mdv.include.metadata_version_oid,
            },
        )

    allowed_protocol: bool | None = (
        bool(local_defs.get("hasProtocol")) if local_defs is not None else None
    )
    allowed_se_oids: set[str] | None = (
        set(local_defs.get("studyEvents") or []) if local_defs is not None else None
    )
    allowed_form_oids: set[str] | None = (
        set(local_defs.get("forms") or []) if local_defs is not None else None
    )
    allowed_ig_oids: set[str] | None = (
        set(local_defs.get("itemGroups") or []) if local_defs is not None else None
    )
    allowed_item_oids: set[str] | None = (
        set(local_defs.get("items") or []) if local_defs is not None else None
    )
    allowed_cl_oids: set[str] | None = (
        set(local_defs.get("codeLists") or []) if local_defs is not None else None
    )
    allowed_cond_oids: set[str] | None = (
        set(local_defs.get("conditions") or []) if local_defs is not None else None
    )
    allowed_meth_oids: set[str] | None = (
        set(local_defs.get("methods") or []) if local_defs is not None else None
    )

    effective_extra_meta = dict(datadict.metadata.extraAttributes)
    if extra_event_oids:
        visits_list = [
            dict(v) for v in (effective_extra_meta.get("visits") or []) if isinstance(v, dict)
        ]
        known_v_oids = {str(v.get("oid")) for v in visits_list if v.get("oid")}
        missing_events = sorted(extra_event_oids - known_v_oids)
        if missing_events:
            all_form_refs = [
                {"formOid": f.formKey, "orderNumber": idx, "mandatory": "No"}
                for idx, f in enumerate(sorted_forms, 1)
            ]
            for se_oid in missing_events:
                is_unsched = se_oid == "SE.UNSCHEDULED"
                visits_list.append(
                    {
                        "oid": se_oid,
                        "name": "Unscheduled" if is_unsched else se_oid,
                        "repeating": "Yes",
                        "type": "Unscheduled" if is_unsched else "Scheduled",
                        "forms": all_form_refs,
                    }
                )
                if allowed_se_oids is not None:
                    allowed_se_oids.add(se_oid)
            effective_extra_meta["visits"] = visits_list
            proto_copy = dict(effective_extra_meta.get("protocol") or {})
            se_refs_copy = [
                dict(r) for r in (proto_copy.get("studyEventRefs") or []) if isinstance(r, dict)
            ]
            known_proto_oids = {str(r.get("studyEventOid")) for r in se_refs_copy}
            for se_oid in missing_events:
                if se_oid not in known_proto_oids:
                    se_refs_copy.append(
                        {
                            "studyEventOid": se_oid,
                            "orderNumber": len(se_refs_copy) + 1,
                            "mandatory": "No",
                        }
                    )
            proto_copy["studyEventRefs"] = se_refs_copy
            effective_extra_meta["protocol"] = proto_copy
            if allowed_protocol is False:
                allowed_protocol = True

    _emit_protocol_and_visits(
        mdv_elem,
        effective_extra_meta,
        protocol_aliases=datadict.metadata.aliases,
        allowed_protocol=allowed_protocol,
        allowed_se_oids=allowed_se_oids,
    )

    explicit_cls_by_oid: dict[str, CodeList] = {
        cl.oid: cl
        for cl in sorted(datadict.codeLists, key=lambda item: item.oid or "")
        if cl.oid.strip()
    }
    sorted_vars_by_form, oid_by_occ, _ = _allocate_item_oids(sorted_forms)
    cl_oid_by_occ, codelist_elements = _allocate_codelist_oids(
        sorted_forms,
        sorted_vars_by_form,
        explicit_codelists=explicit_cls_by_oid,
    )

    used_item_oids: set[str] = set(oid_by_occ.values())
    used_cl_oids: set[str] = set(explicit_cls_by_oid.keys()) | set(cl_oid_by_occ.values())
    item_sig_by_oid: dict[str, Any] = {}
    var_index_by_form_and_name: list[dict[str, int]] = []
    item_meta_by_oid: dict[str, tuple[str, str | None]] = {}
    for f_idx, _form in enumerate(sorted_forms):
        name_to_idx: dict[str, int] = {}
        for v_idx, var in enumerate(sorted_vars_by_form[f_idx]):
            alloc_oid = oid_by_occ[(f_idx, v_idx)]
            name_to_idx.setdefault(var.variableName, v_idx)
            item_sig_by_oid.setdefault(alloc_oid, _item_def_signature(var))
            item_meta_by_oid[alloc_oid] = (var.variableName, var.label)
        var_index_by_form_and_name.append(name_to_idx)

    def _resolve_codelist_for_aux_var(var: Variable, scope_prefix: str) -> str | None:
        if var.codeListOid and var.codeListOid in explicit_cls_by_oid:
            exp_cl = explicit_cls_by_oid[var.codeListOid]
            if (exp_cl.externalCodeList and not var.choices) or (
                _choices_signature(var.choices) == _choices_signature(exp_cl.choices)
            ):
                return exp_cl.oid
        if not var.choices:
            return None
        cl_sig = _codelist_signature(var)
        if cl_sig is None:
            return None
        cl_dtype, _ = cl_sig
        for existing_oid, _, existing_dtype, existing_choices in codelist_elements:
            if existing_dtype == cl_dtype and _choices_signature(
                existing_choices
            ) == _choices_signature(var.choices):
                return existing_oid
        base_var = var.variableName.strip() or "ITEM"
        cand_prefix = f"CL.{scope_prefix}.{base_var}" if scope_prefix else f"CL_{base_var}"
        new_cl_oid = _allocate_codelist_oid(cand_prefix, used_cl_oids)
        codelist_elements.append((new_cl_oid, f"{base_var} CodeList", cl_dtype, var.choices))
        return new_cl_oid

    # 2. FormDef elements
    resolved_igs_by_form: list[list[tuple[ItemGroup, list[tuple[Variable, str, str | None]]]]] = []
    referencing_groups_by_oid: dict[str, list[tuple[str, str | None]]] = {}
    queued_item_defs: list[tuple[Variable, str, str, str | None]] = []
    queued_item_oids: set[str] = set()

    def _queue_item_def(
        var: Variable,
        form_key: str,
        ig_oid: str | None,
        item_oid: str,
        cl_oid: str | None,
    ) -> None:
        item_meta_by_oid[item_oid] = (var.variableName, var.label)
        ref_list = referencing_groups_by_oid.setdefault(item_oid, [])
        pair = (form_key, ig_oid)
        if pair not in ref_list:
            ref_list.append(pair)
        if item_oid not in queued_item_oids:
            queued_item_oids.add(item_oid)
            queued_item_defs.append((var, form_key, item_oid, cl_oid))

    for f_idx, form in enumerate(sorted_forms):
        emit_this_form = allowed_form_oids is None or form.formKey in allowed_form_oids
        form_elem: ET.Element | None = None
        if emit_this_form:
            form_attribs: dict[str, str] = {
                "OID": form.formKey,
                "Name": form.formName or form.formKey,
                "Repeating": _format_odm_yes_no(
                    form.extraAttributes.get("repeating"), default="No"
                ),
            }
            if form.formType:
                form_attribs["FormType"] = form.formType
            if (f_comment := form.extraAttributes.get("comment")) and str(f_comment).strip():
                form_attribs["Comment"] = str(f_comment).strip()
            norm_fid = normalize_form_id(form.formId, form_key=form.formKey)
            if norm_fid is not None:
                form_attribs[f"{{{IMEDNET_NS}}}FormId"] = str(norm_fid)

            form_elem = ET.SubElement(mdv_elem, f"{{{ODM_NS}}}FormDef", form_attribs)
            if (f_desc := form.extraAttributes.get("description")) and str(f_desc).strip():
                desc_elem = ET.SubElement(form_elem, f"{{{ODM_NS}}}Description")
                tt_desc = ET.SubElement(
                    desc_elem, f"{{{ODM_NS}}}TranslatedText", {"xml:lang": "en"}
                )
                tt_desc.text = str(f_desc)

        form_resolved_igs: list[tuple[ItemGroup, list[tuple[Variable, str, str | None]]]] = []
        if form.itemGroups:
            sorted_form_igs = sorted(
                form.itemGroups,
                key=lambda ig: _sort_key_int_then_str(ig.orderNumber, ig.oid),
            )
            covered_var_names: set[str] = set()
            for ig_idx, ig in enumerate(sorted_form_igs, 1):
                if form_elem is not None:
                    ig_ref_attribs: dict[str, str] = {
                        "ItemGroupOID": ig.oid,
                        "OrderNumber": str(
                            ig.orderNumber if ig.orderNumber is not None else ig_idx
                        ),
                        "Mandatory": _format_odm_yes_no(ig.mandatory, default="No"),
                    }
                    cond_val = ig.collectionExceptionConditionOid or (
                        str(form.extraAttributes["collectionExceptionConditionOid"]).strip()
                        if len(sorted_form_igs) == 1
                        and form.extraAttributes.get("collectionExceptionConditionOid")
                        else None
                    )
                    if cond_val:
                        ig_ref_attribs["CollectionExceptionConditionOID"] = cond_val
                    ET.SubElement(form_elem, f"{{{ODM_NS}}}ItemGroupRef", ig_ref_attribs)

                ig_var_entries: list[tuple[Variable, str, str | None]] = []
                for ig_var in sorted(
                    ig.variables,
                    key=lambda v: _sort_key_int_then_str(v.sequence, v.variableName),
                ):
                    covered_var_names.add(ig_var.variableName)
                    pres_raw = ig_var.extraAttributes.get("itemOID")
                    pres_oid = pres_raw.strip() if isinstance(pres_raw, str) else ""
                    mapped_v_idx = var_index_by_form_and_name[f_idx].get(ig_var.variableName)
                    default_oid = (
                        oid_by_occ[(f_idx, mapped_v_idx)] if mapped_v_idx is not None else None
                    )
                    ig_var_sig = _item_def_signature(ig_var)
                    if pres_oid and (
                        pres_oid not in item_sig_by_oid or item_sig_by_oid[pres_oid] == ig_var_sig
                    ):
                        resolved_oid = pres_oid
                        used_item_oids.add(resolved_oid)
                        item_sig_by_oid[resolved_oid] = ig_var_sig
                    elif default_oid and item_sig_by_oid.get(default_oid) == ig_var_sig:
                        resolved_oid = default_oid
                    else:
                        resolved_oid = _allocate_scoped_oid(
                            ig.oid,
                            ig_var.variableName,
                            used_item_oids,
                            set(),
                        )
                        item_sig_by_oid[resolved_oid] = ig_var_sig

                    if mapped_v_idx is not None and resolved_oid == default_oid:
                        resolved_cl_oid = cl_oid_by_occ.get((f_idx, mapped_v_idx))
                    else:
                        resolved_cl_oid = _resolve_codelist_for_aux_var(ig_var, ig.oid)
                    ig_var_entries.append((ig_var, resolved_oid, resolved_cl_oid))
                    _queue_item_def(ig_var, form.formKey, ig.oid, resolved_oid, resolved_cl_oid)
                form_resolved_igs.append((ig, ig_var_entries))

            leftover_vars = [
                (v_idx, var)
                for v_idx, var in enumerate(sorted_vars_by_form[f_idx])
                if var.variableName not in covered_var_names
            ]
            if leftover_vars:
                extra_ig_oid = f"IG_{form.formKey}_EXTRA"
                existing_ig_oids = {ig.oid for ig in sorted_form_igs}
                suffix = 2
                while extra_ig_oid in existing_ig_oids:
                    extra_ig_oid = f"IG_{form.formKey}_EXTRA_{suffix}"
                    suffix += 1
                next_order = len(sorted_form_igs) + 1
                if form_elem is not None:
                    ET.SubElement(
                        form_elem,
                        f"{{{ODM_NS}}}ItemGroupRef",
                        {
                            "ItemGroupOID": extra_ig_oid,
                            "OrderNumber": str(next_order),
                            "Mandatory": "No",
                        },
                    )
                extra_entries: list[tuple[Variable, str, str | None]] = []
                for v_idx, var in leftover_vars:
                    resolved_oid = oid_by_occ[(f_idx, v_idx)]
                    resolved_cl_oid = cl_oid_by_occ.get((f_idx, v_idx))
                    extra_entries.append((var, resolved_oid, resolved_cl_oid))
                    _queue_item_def(var, form.formKey, extra_ig_oid, resolved_oid, resolved_cl_oid)
                synth_extra_ig = ItemGroup(
                    oid=extra_ig_oid,
                    name=f"{form.formName or form.formKey} Extra Details",
                    repeating=False,
                    mandatory=False,
                    orderNumber=next_order,
                    variables=[var for _, var in leftover_vars],
                )
                form_resolved_igs.append((synth_extra_ig, extra_entries))
        else:
            raw_ig_oid = form.extraAttributes.get("itemGroupOID")
            ig_oid = (
                raw_ig_oid.strip()
                if isinstance(raw_ig_oid, str) and raw_ig_oid.strip()
                else f"IG_{form.formKey}"
            )
            ig_cond = form.extraAttributes.get("collectionExceptionConditionOid")
            ig_cond_str = str(ig_cond).strip() if ig_cond and str(ig_cond).strip() else None
            if form_elem is not None:
                ig_ref_attribs = {
                    "ItemGroupOID": ig_oid,
                    "OrderNumber": "1",
                    "Mandatory": _format_odm_yes_no(
                        form.extraAttributes.get("mandatory"), default="No"
                    ),
                }
                if ig_cond_str:
                    ig_ref_attribs["CollectionExceptionConditionOID"] = ig_cond_str
                ET.SubElement(
                    form_elem,
                    f"{{{ODM_NS}}}ItemGroupRef",
                    ig_ref_attribs,
                )

            domain = _extract_sdtm_attr(form, "Domain")
            sas_dataset = _extract_sdtm_attr(form, "SASDatasetName")
            purpose = _extract_sdtm_attr(form, "Purpose")
            if not domain or not sas_dataset or not purpose:
                for child_var in form.variables:
                    if not domain:
                        domain = _extract_sdtm_attr(child_var, "Domain")
                    if not sas_dataset:
                        sas_dataset = _extract_sdtm_attr(child_var, "SASDatasetName")
                    if not purpose:
                        purpose = _extract_sdtm_attr(child_var, "Purpose")
                    if domain and sas_dataset and purpose:
                        break

            is_ref_flag: bool | None = (
                True
                if (
                    ig_oid in extra_ref_ig_items
                    or _format_odm_yes_no(form.extraAttributes.get("isReferenceData"), default="No")
                    == "Yes"
                )
                else None
            )
            synth_ig = ItemGroup(
                oid=ig_oid,
                name=f"{form.formName or form.formKey} Details",
                repeating=(
                    _format_odm_yes_no(form.extraAttributes.get("repeating"), default="No") == "Yes"
                ),
                isReferenceData=is_ref_flag,
                mandatory=(
                    _format_odm_yes_no(form.extraAttributes.get("mandatory"), default="No") == "Yes"
                ),
                orderNumber=1,
                sasDatasetName=sas_dataset,
                domain=domain,
                origin=_extract_sdtm_attr(form, "Origin"),
                role=_extract_sdtm_attr(form, "Role"),
                purpose=purpose,
                collectionExceptionConditionOid=ig_cond_str,
                variables=list(sorted_vars_by_form[f_idx]),
            )
            flat_entries: list[tuple[Variable, str, str | None]] = []
            for v_idx, var in enumerate(sorted_vars_by_form[f_idx]):
                resolved_oid = oid_by_occ[(f_idx, v_idx)]
                resolved_cl_oid = cl_oid_by_occ.get((f_idx, v_idx))
                flat_entries.append((var, resolved_oid, resolved_cl_oid))
                _queue_item_def(var, form.formKey, ig_oid, resolved_oid, resolved_cl_oid)
            form_resolved_igs.append((synth_ig, flat_entries))

        if form_elem is not None:
            _emit_aliases(form_elem, form.aliases)
        resolved_igs_by_form.append(form_resolved_igs)

    # Resolve standalone DataDictionary.referenceItemGroups
    resolved_standalone_ref_igs: list[tuple[ItemGroup, list[tuple[Variable, str, str | None]]]] = []
    for ref_ig in sorted(
        datadict.referenceItemGroups,
        key=lambda ig: _sort_key_int_then_str(ig.orderNumber, ig.oid),
    ):
        ref_entries: list[tuple[Variable, str, str | None]] = []
        for ref_var in sorted(
            ref_ig.variables,
            key=lambda v: _sort_key_int_then_str(v.sequence, v.variableName),
        ):
            pres_raw = ref_var.extraAttributes.get("itemOID")
            pres_oid = pres_raw.strip() if isinstance(pres_raw, str) else ""
            ref_var_sig = _item_def_signature(ref_var)
            if pres_oid and (
                pres_oid not in item_sig_by_oid or item_sig_by_oid[pres_oid] == ref_var_sig
            ):
                ref_item_oid = pres_oid
                used_item_oids.add(ref_item_oid)
                item_sig_by_oid[ref_item_oid] = ref_var_sig
            else:
                matching_existing = next(
                    (
                        oid
                        for oid, sig in item_sig_by_oid.items()
                        if sig == ref_var_sig
                        and item_meta_by_oid.get(oid, ("", None))[0] == ref_var.variableName
                    ),
                    None,
                )
                if matching_existing is not None:
                    ref_item_oid = matching_existing
                elif (
                    ref_var.variableName.strip()
                    and ref_var.variableName.strip() not in used_item_oids
                ):
                    ref_item_oid = _allocate_unscoped_oid(ref_var.variableName, used_item_oids)
                    item_sig_by_oid[ref_item_oid] = ref_var_sig
                else:
                    ref_item_oid = _allocate_scoped_oid(
                        ref_ig.oid,
                        ref_var.variableName,
                        used_item_oids,
                        set(),
                    )
                    item_sig_by_oid[ref_item_oid] = ref_var_sig

            ref_cl_oid = _resolve_codelist_for_aux_var(ref_var, ref_ig.oid)
            ref_entries.append((ref_var, ref_item_oid, ref_cl_oid))
            _queue_item_def(ref_var, "", ref_ig.oid, ref_item_oid, ref_cl_oid)
        resolved_standalone_ref_igs.append((ref_ig, ref_entries))

    # 3. ItemGroupDef elements
    emitted_ig_oids: set[str] = set()
    referenced_role_codelists: dict[str, list[str]] = {}

    def _emit_item_group_def(
        ig: ItemGroup,
        var_entries: list[tuple[Variable, str, str | None]],
    ) -> None:
        if ig.oid in emitted_ig_oids:
            return
        emitted_ig_oids.add(ig.oid)
        if allowed_ig_oids is not None and ig.oid not in allowed_ig_oids:
            return
        ig_attribs: dict[str, str] = {
            "OID": ig.oid,
            "Name": ig.name or ig.oid,
            "Repeating": _format_odm_yes_no(ig.repeating, default="No"),
        }
        if ig.isReferenceData is not None:
            ig_attribs["IsReferenceData"] = _format_odm_yes_no(ig.isReferenceData, default="No")
        elif ig.oid in extra_ref_ig_items:
            ig_attribs["IsReferenceData"] = "Yes"
        if ig.sasDatasetName:
            ig_attribs["SASDatasetName"] = ig.sasDatasetName
        if ig.domain:
            ig_attribs["Domain"] = ig.domain
        if ig.origin:
            ig_attribs["Origin"] = ig.origin
        if ig.role:
            ig_attribs["Role"] = ig.role
        if ig.purpose:
            ig_attribs["Purpose"] = ig.purpose
        if ig.comment:
            ig_attribs["Comment"] = ig.comment

        ig_elem = ET.SubElement(
            mdv_elem,
            f"{{{ODM_NS}}}ItemGroupDef",
            ig_attribs,
        )
        if ig.description:
            desc_elem = ET.SubElement(ig_elem, f"{{{ODM_NS}}}Description")
            tt_desc = ET.SubElement(desc_elem, f"{{{ODM_NS}}}TranslatedText", {"xml:lang": "en"})
            tt_desc.text = ig.description
        for v_idx, (var, item_oid, _) in enumerate(var_entries, 1):
            _emit_item_ref_elem(ig_elem, var, item_oid, v_idx, referenced_role_codelists)
        _emit_aliases(ig_elem, ig.aliases)

    for form_igs in resolved_igs_by_form:
        for ig, var_entries in form_igs:
            _emit_item_group_def(ig, var_entries)

    for ref_ig, ref_entries in resolved_standalone_ref_igs:
        _emit_item_group_def(ref_ig, ref_entries)

    extra_ref_item_oids: list[str] = []
    for ref_ig_oid in sorted(extra_ref_ig_items):
        if ref_ig_oid in emitted_ig_oids:
            continue
        emitted_ig_oids.add(ref_ig_oid)
        ref_ig_elem = ET.SubElement(
            mdv_elem,
            f"{{{ODM_NS}}}ItemGroupDef",
            {
                "OID": ref_ig_oid,
                "Name": ref_ig_oid,
                "Repeating": "Yes",
                "IsReferenceData": "Yes",
            },
        )
        for idx, ref_item_oid in enumerate(sorted(extra_ref_ig_items[ref_ig_oid]), 1):
            ET.SubElement(
                ref_ig_elem,
                f"{{{ODM_NS}}}ItemRef",
                {"ItemOID": ref_item_oid, "OrderNumber": str(idx), "Mandatory": "No"},
            )
            if ref_item_oid not in extra_ref_item_oids:
                extra_ref_item_oids.append(ref_item_oid)

    # 4. ItemDef elements
    emitted_item_defs: set[str] = set()
    for var, form_key, item_oid, item_cl_oid in queued_item_defs:
        emitted_item_defs.add(item_oid)
        if allowed_item_oids is not None and item_oid not in allowed_item_oids:
            continue
        has_choices_or_cl = bool(var.choices or item_cl_oid)
        datatype, control_type = _map_to_odm_datatype(
            var.variableType,
            precision=var.precision,
            has_choices=has_choices_or_cl,
            extra_attributes=var.extraAttributes,
        )
        vt_norm = normalize_variable_type(var.variableType, precision=var.precision)

        item_attribs: dict[str, str] = {
            "OID": item_oid,
            "Name": var.variableName,
            "DataType": datatype,
        }
        vendor_item_attribs: dict[str, str] = {}
        if vt_norm in _ROUNDTRIP_VENDOR_VARIABLE_TYPES or (
            vt_norm
            and datatype in _PRESERVED_ODM_DATA_TYPES
            and vt_norm != normalize_variable_type(datatype)
        ):
            vendor_item_attribs[f"{{{IMEDNET_NS}}}VariableType"] = vt_norm
        ref_groups = referencing_groups_by_oid.get(item_oid, [(form_key, None)])
        if any(
            _default_unwrapped_name(item_oid, fk, ig_oid) != var.variableName
            or (fk and var.variableName.startswith((f"{fk}.", f"IT.{fk}.", f"IG_{fk}.")))
            or (ig_oid and var.variableName.startswith((f"{ig_oid}.",)))
            for fk, ig_oid in ref_groups
        ):
            vendor_item_attribs[f"{{{IMEDNET_NS}}}VariableName"] = var.variableName
        if var.format is not None and str(var.format).strip():
            fmt_str = str(var.format).strip()
            if fmt_str.isascii() and fmt_str.isdigit() and int(fmt_str) > 0:
                item_attribs["Length"] = fmt_str
            else:
                vendor_item_attribs[f"{{{IMEDNET_NS}}}Format"] = fmt_str
        if var.precision is not None and str(var.precision).strip():
            prec_str = str(var.precision).strip()
            if prec_str.isascii() and prec_str.isdigit():
                item_attribs["SignificantDigits"] = prec_str
            else:
                vendor_item_attribs[f"{{{IMEDNET_NS}}}Precision"] = prec_str
        if (ident_val := var.extraAttributes.get("identifier")) is not None:
            if isinstance(ident_val, bool):
                if ident_val:
                    vendor_item_attribs[f"{{{IMEDNET_NS}}}Identifier"] = "y"
            elif str(ident_val).strip():
                vendor_item_attribs[f"{{{IMEDNET_NS}}}Identifier"] = str(ident_val).strip()
        if (branch_val := var.extraAttributes.get("branchingLogic")) is not None and str(
            branch_val
        ).strip():
            vendor_item_attribs[f"{{{IMEDNET_NS}}}BranchingLogic"] = str(branch_val)
        if (calc_val := var.extraAttributes.get("calculation")) is not None and str(
            calc_val
        ).strip():
            vendor_item_attribs[f"{{{IMEDNET_NS}}}Calculation"] = str(calc_val)
        if control_type:
            item_attribs["ControlType"] = control_type

        origin_desc = _extract_sdtm_attr(var, "originDescription")
        origin_source = _extract_sdtm_attr(var, "originSource")
        has_origin_child = bool(origin_desc or origin_source)
        for sdtm_key in ("SDSVarName", "SASFieldName", "Origin", "Comment"):
            if sdtm_key == "Origin" and has_origin_child:
                continue
            if sdtm_val := _extract_sdtm_attr(var, sdtm_key):
                item_attribs[sdtm_key] = sdtm_val
        item_attribs.update(vendor_item_attribs)

        item_elem = ET.SubElement(mdv_elem, f"{{{ODM_NS}}}ItemDef", item_attribs)
        if var.label:
            q_elem = ET.SubElement(item_elem, f"{{{ODM_NS}}}Question")
            tt_elem = ET.SubElement(q_elem, f"{{{ODM_NS}}}TranslatedText", {"xml:lang": "en"})
            tt_elem.text = var.label

        for unit in normalize_measurement_units(var.extraAttributes):
            ET.SubElement(
                item_elem,
                f"{{{ODM_NS}}}MeasurementUnitRef",
                {"MeasurementUnitOID": unit["oid"]},
            )

        for rc in normalize_variable_bounds(var.extraAttributes):
            rc_attribs: dict[str, str] = {
                "SoftHard": str(rc.get("softHard") or "Soft"),
            }
            if comp := rc.get("comparator"):
                rc_attribs["Comparator"] = str(comp)
            rc_elem = ET.SubElement(item_elem, f"{{{ODM_NS}}}RangeCheck", rc_attribs)
            if "checkValues" in rc and isinstance(rc["checkValues"], list):
                for cv in rc["checkValues"]:
                    cv_elem = ET.SubElement(rc_elem, f"{{{ODM_NS}}}CheckValue")
                    cv_elem.text = str(cv)
            elif (cv_single := rc.get("checkValue")) is not None:
                cv_elem = ET.SubElement(rc_elem, f"{{{ODM_NS}}}CheckValue")
                cv_elem.text = str(cv_single)
            if fe := rc.get("formalExpression"):
                fe_attribs: dict[str, str] = {}
                if ctx := rc.get("context"):
                    fe_attribs["Context"] = str(ctx)
                fe_elem = ET.SubElement(rc_elem, f"{{{ODM_NS}}}FormalExpression", fe_attribs)
                fe_elem.text = str(fe)
            if rc_mu := rc.get("measurementUnitOid"):
                ET.SubElement(
                    rc_elem,
                    f"{{{ODM_NS}}}MeasurementUnitRef",
                    {"MeasurementUnitOID": str(rc_mu)},
                )
            if err_msg := rc.get("errorMessage"):
                err_elem = ET.SubElement(rc_elem, f"{{{ODM_NS}}}ErrorMessage")
                tt_err = ET.SubElement(err_elem, f"{{{ODM_NS}}}TranslatedText", {"xml:lang": "en"})
                tt_err.text = str(err_msg)

        if item_cl_oid:
            ET.SubElement(item_elem, f"{{{ODM_NS}}}CodeListRef", {"CodeListOID": item_cl_oid})

        if has_origin_child:
            origin_attribs: dict[str, str] = {}
            if origin_type := _extract_sdtm_attr(var, "Origin"):
                origin_attribs["Type"] = origin_type
            if origin_source:
                origin_attribs["Source"] = origin_source
            origin_elem = ET.SubElement(item_elem, f"{{{ODM_NS}}}Origin", origin_attribs)
            if origin_desc:
                od_elem = ET.SubElement(origin_elem, f"{{{ODM_NS}}}Description")
                tt_od = ET.SubElement(od_elem, f"{{{ODM_NS}}}TranslatedText", {"xml:lang": "en"})
                tt_od.text = origin_desc

        _emit_aliases(item_elem, var.aliases)

    for ref_item_oid in extra_ref_item_oids:
        if ref_item_oid not in emitted_item_defs:
            emitted_item_defs.add(ref_item_oid)
            item_meta_by_oid.setdefault(ref_item_oid, (ref_item_oid, None))
            ET.SubElement(
                mdv_elem,
                f"{{{ODM_NS}}}ItemDef",
                {"OID": ref_item_oid, "Name": ref_item_oid, "DataType": "text"},
            )

    # 5. CodeList elements
    emitted_cl_oids: set[str] = set()
    for cl_oid, exp_cl in explicit_cls_by_oid.items():
        emitted_cl_oids.add(cl_oid)
        if allowed_cl_oids is not None and cl_oid not in allowed_cl_oids:
            continue
        cl_attribs: dict[str, str] = {
            "OID": exp_cl.oid,
            "Name": exp_cl.name or exp_cl.oid,
            "DataType": exp_cl.dataType or "text",
        }
        if exp_cl.sasFormatName:
            cl_attribs["SASFormatName"] = exp_cl.sasFormatName
        cl_elem = ET.SubElement(mdv_elem, f"{{{ODM_NS}}}CodeList", cl_attribs)
        if exp_cl.description:
            desc_elem = ET.SubElement(cl_elem, f"{{{ODM_NS}}}Description")
            tt_desc = ET.SubElement(desc_elem, f"{{{ODM_NS}}}TranslatedText", {"xml:lang": "en"})
            tt_desc.text = exp_cl.description
        _emit_codelist_choices(cl_elem, exp_cl.choices)
        if exp_cl.externalCodeList:
            ext_attribs = {
                k: str(v)
                for k in ("Dictionary", "Version", "ref", "href")
                if (v := exp_cl.externalCodeList.get(k)) is not None and str(v).strip()
            }
            ET.SubElement(cl_elem, f"{{{ODM_NS}}}ExternalCodeList", ext_attribs)
        _emit_aliases(cl_elem, exp_cl.aliases)

    for cl_oid, cl_name, cl_dtype, choices in codelist_elements:
        if cl_oid in emitted_cl_oids:
            continue
        emitted_cl_oids.add(cl_oid)
        if allowed_cl_oids is not None and cl_oid not in allowed_cl_oids:
            continue
        cl_elem = ET.SubElement(
            mdv_elem,
            f"{{{ODM_NS}}}CodeList",
            {"OID": cl_oid, "Name": cl_name, "DataType": cl_dtype},
        )
        _emit_codelist_choices(cl_elem, choices)

    role_cls = datadict.metadata.extraAttributes.get("roleCodeLists")
    if isinstance(role_cls, list):
        for rcl in role_cls:
            if not isinstance(rcl, dict):
                continue
            rcl_oid = str(rcl.get("oid") or "").strip()
            if not rcl_oid or rcl_oid in emitted_cl_oids:
                continue
            emitted_cl_oids.add(rcl_oid)
            if allowed_cl_oids is not None and rcl_oid not in allowed_cl_oids:
                continue
            rcl_elem = ET.SubElement(
                mdv_elem,
                f"{{{ODM_NS}}}CodeList",
                {
                    "OID": rcl_oid,
                    "Name": str(rcl.get("name") or rcl_oid),
                    "DataType": str(rcl.get("dataType") or "text"),
                },
            )
            rcl_items = rcl.get("items")
            if isinstance(rcl_items, list):
                for r_idx, r_item in enumerate(rcl_items, 1):
                    if not isinstance(r_item, dict):
                        continue
                    cval = str(r_item.get("choiceValue") or "")
                    ctext = str(r_item.get("choiceText") or cval)
                    pos_str = str(r_item.get("position") or r_idx)
                    if ctext == cval:
                        ET.SubElement(
                            rcl_elem,
                            f"{{{ODM_NS}}}EnumeratedItem",
                            {"CodedValue": cval, "OrderNumber": pos_str},
                        )
                    else:
                        item_child = ET.SubElement(
                            rcl_elem,
                            f"{{{ODM_NS}}}CodeListItem",
                            {"CodedValue": cval, "OrderNumber": pos_str},
                        )
                        decode_elem = ET.SubElement(item_child, f"{{{ODM_NS}}}Decode")
                        tt_child = ET.SubElement(
                            decode_elem, f"{{{ODM_NS}}}TranslatedText", {"xml:lang": "en"}
                        )
                        tt_child.text = ctext

    for rcl_oid, role_values in referenced_role_codelists.items():
        if rcl_oid in emitted_cl_oids:
            continue
        emitted_cl_oids.add(rcl_oid)
        if allowed_cl_oids is not None and rcl_oid not in allowed_cl_oids:
            continue
        rcl_elem = ET.SubElement(
            mdv_elem,
            f"{{{ODM_NS}}}CodeList",
            {
                "OID": rcl_oid,
                "Name": rcl_oid,
                "DataType": "text",
                f"{{{IMEDNET_NS}}}SyntheticRoleCodeList": "Yes",
            },
        )
        for r_idx, r_val in enumerate(role_values or ["Role"], 1):
            ET.SubElement(
                rcl_elem,
                f"{{{ODM_NS}}}EnumeratedItem",
                {"CodedValue": r_val, "OrderNumber": str(r_idx)},
            )

    for fcl_oid, flag_vals in sorted(extra_flag_codelists.items()):
        if fcl_oid in emitted_cl_oids:
            continue
        emitted_cl_oids.add(fcl_oid)
        fcl_elem = ET.SubElement(
            mdv_elem,
            f"{{{ODM_NS}}}CodeList",
            {
                "OID": fcl_oid,
                "Name": fcl_oid,
                "DataType": "text",
                f"{{{IMEDNET_NS}}}SyntheticRoleCodeList": "Yes",
            },
        )
        for f_idx_v, f_val in enumerate(flag_vals or ["Open"], 1):
            ET.SubElement(
                fcl_elem,
                f"{{{ODM_NS}}}EnumeratedItem",
                {"CodedValue": f_val, "OrderNumber": str(f_idx_v)},
            )

    # 6. ConditionDef and MethodDef elements
    scoped_rules: list[tuple[str | None, BusinessLogicRule]] = []
    for form in sorted_forms:
        sorted_form_rules = sorted(
            form.businessLogic,
            key=lambda r: _sort_key_int_then_str(r.sequence, str(r.id) if r.id is not None else ""),
        )
        for rule in sorted_form_rules:
            scoped_rules.append((form.formKey, rule))
    sorted_unassigned_rules = sorted(
        datadict.unassignedBusinessLogic,
        key=lambda r: _sort_key_int_then_str(r.sequence, str(r.id) if r.id is not None else ""),
    )
    for rule in sorted_unassigned_rules:
        scoped_rules.append((None, rule))
    if scoped_rules:
        _emit_formal_rules(
            mdv_elem,
            scoped_rules,
            allowed_condition_oids=allowed_cond_oids,
            allowed_method_oids=allowed_meth_oids,
        )

    return item_meta_by_oid


def _build_study_metadata_elem(
    primary_datadict: DataDictionary,
    *,
    study_key: str,
    mdv_entries: Sequence[OdmMetaDataVersion],
    extra_events_by_mdv: dict[str, set[str]],
    extra_flags_by_mdv: dict[str, dict[str, list[str]]],
    extra_refs_by_mdv: dict[str, dict[str, set[str]]],
) -> tuple[ET.Element, dict[str, tuple[str, str | None]]]:
    """Construct ``<Study>`` with ``<BasicDefinitions>`` and all ``<MetaDataVersion>`` elements."""
    study_name = (
        getattr(primary_datadict.metadata, "studyName", None)
        or primary_datadict.metadata.extraAttributes.get("studyName")
        or study_key
    )
    study_description = (
        getattr(primary_datadict.metadata, "studyDescription", None)
        or primary_datadict.metadata.extraAttributes.get("studyDescription")
        or ""
    )
    protocol_name = (
        getattr(primary_datadict.metadata, "protocolName", None)
        or primary_datadict.metadata.extraAttributes.get("protocolName")
        or study_key
    )

    study_elem = ET.Element(f"{{{ODM_NS}}}Study", {"OID": study_key})
    gv_elem = ET.SubElement(study_elem, f"{{{ODM_NS}}}GlobalVariables")
    sn_elem = ET.SubElement(gv_elem, f"{{{ODM_NS}}}StudyName")
    sn_elem.text = str(study_name)

    if study_description:
        sd_elem = ET.SubElement(gv_elem, f"{{{ODM_NS}}}StudyDescription")
        sd_elem.text = str(study_description)
    if protocol_name:
        on_elem = ET.SubElement(gv_elem, f"{{{ODM_NS}}}ProtocolName")
        on_elem.text = str(protocol_name)

    study_units = _collect_study_measurement_units([m.data_dictionary for m in mdv_entries])
    if study_units:
        bd_elem = ET.SubElement(study_elem, f"{{{ODM_NS}}}BasicDefinitions")
        for unit in study_units:
            mu_elem = ET.SubElement(
                bd_elem,
                f"{{{ODM_NS}}}MeasurementUnit",
                {"OID": unit["oid"], "Name": unit["name"]},
            )
            sym_elem = ET.SubElement(mu_elem, f"{{{ODM_NS}}}Symbol")
            tt_sym = ET.SubElement(sym_elem, f"{{{ODM_NS}}}TranslatedText", {"xml:lang": "en"})
            tt_sym.text = unit["symbol"]

    combined_item_meta: dict[str, tuple[str, str | None]] = {}
    for mdv in mdv_entries:
        mdv_meta = _append_meta_data_version_elem(
            study_elem,
            mdv,
            extra_event_oids=extra_events_by_mdv.get(mdv.oid, set()),
            extra_flag_codelists=extra_flags_by_mdv.get(mdv.oid, {}),
            extra_ref_ig_items=extra_refs_by_mdv.get(mdv.oid, {}),
        )
        for item_oid, meta_pair in mdv_meta.items():
            combined_item_meta.setdefault(item_oid, meta_pair)

    return study_elem, combined_item_meta


def _xml_escape_attr(value: str) -> str:
    """Escape XML attribute text safely."""
    return (
        value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
    )


def write_odm_xml_stream(
    datadict: DataDictionary | OdmArchive,
    target: TextIO | BinaryIO | Path | str,
    *,
    file_oid: str | None = None,
    creation_datetime: str | None = None,
    meta_data_version_oid: str = "MDV.001",
    meta_data_version_name: str | None = None,
    indent: str = "  ",
    odm_version: str | None = None,
    file_type: str | None = None,
    originator: str | None = None,
    source_system: str | None = None,
    source_system_version: str | None = None,
    admin_data: Sequence[OdmAdminData] = (),
    reference_data: Sequence[OdmReferenceData] = (),
    clinical_data: Sequence[OdmClinicalData] = (),
    subject_stream: Iterable[OdmSubjectData] | None = None,
    mask_phi: bool = True,
    custom_phi_keys: Collection[str] | None = None,
    validate_xsd: bool = True,
) -> None:
    """Stream CDISC ODM XML (1.3 or 1.3.2) incrementally without materializing all SubjectData."""
    ET.register_namespace("", ODM_NS)
    ET.register_namespace("imednet", IMEDNET_NS)

    if isinstance(datadict, OdmArchive):
        archive = datadict
        dd = archive.data_dictionary
        admin_list = list(admin_data) if admin_data else list(archive.admin_data)
        ref_list = list(reference_data) if reference_data else list(archive.reference_data)
        clin_list = list(clinical_data) if clinical_data else list(archive.clinical_data)
        eff_odm_ver = odm_version or archive.odm_version or "1.3.2"
        eff_file_type = file_type or archive.file_type or "Snapshot"
        eff_file_oid: str | None = file_oid or archive.file_oid
        eff_creation_dt = creation_datetime or archive.creation_datetime
        eff_mdv_oid = (
            meta_data_version_oid
            if meta_data_version_oid != "MDV.001"
            else (archive.metadata_version_oid or "MDV.001")
        )
        eff_mdv_name = meta_data_version_name or archive.metadata_version_name
        eff_originator = originator if originator is not None else archive.originator
        eff_source_sys = source_system if source_system is not None else archive.source_system
        eff_source_ver = (
            source_system_version
            if source_system_version is not None
            else archive.source_system_version
        )
        eff_as_of = archive.as_of_datetime
        eff_desc = archive.description
        raw_mdv_versions = list(archive.metadata_versions)
    else:
        dd = datadict
        admin_list = list(admin_data)
        ref_list = list(reference_data)
        clin_list = list(clinical_data)
        has_containers = bool(admin_list or ref_list or clin_list or subject_stream is not None)
        eff_odm_ver = odm_version or ("1.3.2" if has_containers else "1.3")
        eff_file_type = file_type or "Snapshot"
        eff_file_oid = file_oid
        eff_creation_dt = creation_datetime
        eff_mdv_oid = meta_data_version_oid
        eff_mdv_name = meta_data_version_name
        eff_originator = originator
        eff_source_sys = source_system
        eff_source_ver = source_system_version
        eff_as_of = None
        eff_desc = None
        raw_mdv_versions = []

    study_key = dd.metadata.studyKey or "STUDY_001"
    now_iso = eff_creation_dt or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S")
    f_oid = eff_file_oid or f"ODM_{study_key}_{now_iso}"
    mdv_name = (
        eff_mdv_name
        or getattr(dd.metadata, "metaDataVersionName", None)
        or "Initial Metadata Version"
    )
    allow_remove = eff_file_type == "Transactional"

    if len(raw_mdv_versions) > 1:
        mdv_entries: list[OdmMetaDataVersion] = raw_mdv_versions
    elif len(raw_mdv_versions) == 1:
        single_mdv = raw_mdv_versions[0]
        use_dd = (
            dd
            if (dd is not single_mdv.data_dictionary and dd != single_mdv.data_dictionary)
            else single_mdv.data_dictionary
        )
        override_oid = eff_mdv_oid if meta_data_version_oid != "MDV.001" else single_mdv.oid
        override_name = eff_mdv_name if meta_data_version_name is not None else single_mdv.name
        mdv_entries = [
            single_mdv.model_copy(
                update={
                    "oid": override_oid,
                    "name": override_name,
                    "data_dictionary": use_dd,
                }
            )
        ]
    else:
        mdv_entries = [
            OdmMetaDataVersion(
                oid=eff_mdv_oid,
                name=mdv_name,
                dataDictionary=dd,
            )
        ]

    primary_mdv_oid = mdv_entries[0].oid
    known_mdv_oids_set = {m.oid for m in mdv_entries}

    # Build PHI sensitivity registry incorporating variables marked with identifier="y" / True
    identifier_phi_keys: set[str] = set(custom_phi_keys or ())
    identifier_phi_keys.update(
        _collect_cdisc_identifier_phi_keys(
            data_dictionaries=(mdv_entry.data_dictionary for mdv_entry in mdv_entries),
        )
    )
    registry = build_study_sensitivity_registry(identifier_phi_keys or None)

    effective_clin_list = list(clin_list)
    if subject_stream is not None and not effective_clin_list:
        effective_clin_list = [
            OdmClinicalData(
                studyOID=study_key,
                metaDataVersionOID=primary_mdv_oid,
            )
        ]

    # Pre-compute ItemOID -> (variableName, label) across all MDVs before consuming subject_stream
    pre_item_meta_by_oid: dict[str, tuple[str, str | None]] = {}
    for mdv_entry in mdv_entries:
        mdv_dd = mdv_entry.data_dictionary
        sorted_forms_pre = sorted(mdv_dd.forms, key=lambda f: f.formKey or "")
        sorted_vars_pre, oid_by_occ_pre, _ = _allocate_item_oids(sorted_forms_pre)
        for f_idx, form_pre in enumerate(sorted_forms_pre):
            for v_idx, var in enumerate(sorted_vars_pre[f_idx]):
                pre_item_meta_by_oid.setdefault(
                    oid_by_occ_pre[(f_idx, v_idx)],
                    (var.variableName, var.label),
                )
            for ig_pre in form_pre.itemGroups:
                for ig_var_pre in ig_pre.variables:
                    if (
                        isinstance(p_oid := ig_var_pre.extraAttributes.get("itemOID"), str)
                        and p_oid.strip()
                    ):
                        pre_item_meta_by_oid.setdefault(
                            p_oid.strip(),
                            (ig_var_pre.variableName, ig_var_pre.label),
                        )
        for ref_ig_pre in mdv_dd.referenceItemGroups:
            for ref_var_pre in ref_ig_pre.variables:
                ref_oid_key = (
                    p_oid.strip()
                    if isinstance(p_oid := ref_var_pre.extraAttributes.get("itemOID"), str)
                    and p_oid.strip()
                    else ref_var_pre.variableName
                )
                pre_item_meta_by_oid.setdefault(
                    ref_oid_key,
                    (ref_var_pre.variableName, ref_var_pre.label),
                )

    # Pre-allocate unique xs:IDs across pool AuditRecords, Signatures, and Annotations
    used_xml_ids: set[str] = set()
    pool_ar_ids_by_ref: list[list[str | None]] = []
    pool_sig_ids_by_ref: list[list[str | None]] = []
    pool_ann_ids_by_ref: list[list[str | None]] = []
    pool_ar_ids_by_clin: list[list[str | None]] = []
    pool_sig_ids_by_clin: list[list[str | None]] = []
    pool_ann_ids_by_clin: list[list[str | None]] = []
    ref_scopes: list[_ContainerIdScope] = []
    clin_scopes: list[_ContainerIdScope] = []
    ann_xml_id_to_scope: dict[str, _ContainerIdScope] = {}

    for ref_pre in ref_list:
        ref_scope = _ContainerIdScope()
        ref_ar_resolved: list[str | None] = []
        for ar_pre in ref_pre.audit_records:
            if ar_pre.id:
                res_id = _allocate_unique_xml_id(ar_pre.id, used_xml_ids)
                ref_ar_resolved.append(res_id)
                ref_scope.audit_id_remap[ar_pre.id] = res_id
                ref_scope.pool_audit_ids.add(ar_pre.id)
            else:
                ref_ar_resolved.append(None)
        pool_ar_ids_by_ref.append(ref_ar_resolved)

        ref_sig_resolved: list[str | None] = []
        for sig_pre in ref_pre.signatures:
            if sig_pre.id:
                res_id = _allocate_unique_xml_id(sig_pre.id, used_xml_ids)
                ref_sig_resolved.append(res_id)
                ref_scope.sig_id_remap[sig_pre.id] = res_id
                ref_scope.pool_sig_ids.add(sig_pre.id)
            else:
                ref_sig_resolved.append(None)
        pool_sig_ids_by_ref.append(ref_sig_resolved)

        ref_ann_resolved: list[str | None] = []
        for ann_pre in ref_pre.annotations:
            if _should_skip_removed_node(ann_pre.transaction_type, allow_remove=allow_remove):
                ref_ann_resolved.append(None)
            elif ann_pre.id:
                res_id = _allocate_unique_xml_id(ann_pre.id, used_xml_ids)
                ref_ann_resolved.append(res_id)
                ref_scope.ann_id_remap[ann_pre.id] = res_id
                ref_scope.pool_ann_ids.add(ann_pre.id)
                ann_xml_id_to_scope[res_id] = ref_scope
            else:
                ref_ann_resolved.append(None)
        pool_ann_ids_by_ref.append(ref_ann_resolved)
        ref_scopes.append(ref_scope)

    for clin_pre in effective_clin_list:
        clin_scope = _ContainerIdScope()
        clin_ar_resolved: list[str | None] = []
        for ar_pre in clin_pre.audit_records:
            if ar_pre.id:
                res_id = _allocate_unique_xml_id(ar_pre.id, used_xml_ids)
                clin_ar_resolved.append(res_id)
                clin_scope.audit_id_remap[ar_pre.id] = res_id
                clin_scope.pool_audit_ids.add(ar_pre.id)
            else:
                clin_ar_resolved.append(None)
        pool_ar_ids_by_clin.append(clin_ar_resolved)

        clin_sig_resolved: list[str | None] = []
        for sig_pre in clin_pre.signatures:
            if sig_pre.id:
                res_id = _allocate_unique_xml_id(sig_pre.id, used_xml_ids)
                clin_sig_resolved.append(res_id)
                clin_scope.sig_id_remap[sig_pre.id] = res_id
                clin_scope.pool_sig_ids.add(sig_pre.id)
            else:
                clin_sig_resolved.append(None)
        pool_sig_ids_by_clin.append(clin_sig_resolved)

        clin_ann_resolved: list[str | None] = []
        for ann_pre in clin_pre.annotations:
            if _should_skip_removed_node(ann_pre.transaction_type, allow_remove=allow_remove):
                clin_ann_resolved.append(None)
            elif ann_pre.id:
                res_id = _allocate_unique_xml_id(ann_pre.id, used_xml_ids)
                clin_ann_resolved.append(res_id)
                clin_scope.ann_id_remap[ann_pre.id] = res_id
                clin_scope.pool_ann_ids.add(ann_pre.id)
                ann_xml_id_to_scope[res_id] = clin_scope
            else:
                clin_ann_resolved.append(None)
        pool_ann_ids_by_clin.append(clin_ann_resolved)
        clin_scopes.append(clin_scope)

    clin_for_scan = (
        [effective_clin_list[0].model_copy(update={"subjects": ()}), *effective_clin_list[1:]]
        if (subject_stream is not None and effective_clin_list)
        else effective_clin_list
    )

    extra_events_by_mdv: dict[str, set[str]] = {m.oid: set() for m in mdv_entries}
    extra_flags_by_mdv: dict[str, dict[str, list[str]]] = {m.oid: {} for m in mdv_entries}
    extra_refs_by_mdv: dict[str, dict[str, set[str]]] = {m.oid: {} for m in mdv_entries}

    for ref_item in ref_list:
        target_mdv = (
            ref_item.metadata_version_oid
            if ref_item.metadata_version_oid in known_mdv_oids_set
            else primary_mdv_oid
        )
        _, r_flags, r_igs = _collect_referenced_archive_defs(
            (), (ref_item,), allow_remove=allow_remove
        )
        mdv_flags = extra_flags_by_mdv[target_mdv]
        for cl_k, vals in r_flags.items():
            bkt = mdv_flags.setdefault(cl_k, [])
            for val in vals:
                if val not in bkt:
                    bkt.append(val)
        mdv_refs = extra_refs_by_mdv[target_mdv]
        for ig_k, it_oids in r_igs.items():
            mdv_refs.setdefault(ig_k, set()).update(it_oids)

    for clin_item in clin_for_scan:
        target_mdv = (
            clin_item.metadata_version_oid
            if clin_item.metadata_version_oid in known_mdv_oids_set
            else primary_mdv_oid
        )
        c_events, c_flags, _ = _collect_referenced_archive_defs(
            (clin_item,), (), allow_remove=allow_remove
        )
        extra_events_by_mdv[target_mdv].update(c_events)
        mdv_flags = extra_flags_by_mdv[target_mdv]
        for cl_k, vals in c_flags.items():
            bkt = mdv_flags.setdefault(cl_k, [])
            for val in vals:
                if val not in bkt:
                    bkt.append(val)

    def _write_chunk(writer: Any, text: str, is_binary: bool) -> None:
        if is_binary:
            writer.write(text.encode("utf-8"))
        else:
            writer.write(text)

    def _strip_all_ns(fragment: str) -> str:
        return fragment.replace(f' xmlns="{ODM_NS}"', "").replace(
            f' xmlns:imednet="{IMEDNET_NS}"', ""
        )

    def _emit_with_optional_subject_spool(handle: Any, is_binary: bool) -> None:
        sensitive_oid_cache: dict[str, bool] = {}

        def _propagate_sensitive_ann_ids(source_scope: _ContainerIdScope) -> None:
            for ann_xml_id in source_scope.sensitive_ann_ids:
                target_scope = ann_xml_id_to_scope.get(ann_xml_id)
                if target_scope is not None and target_scope is not source_scope:
                    target_scope.sensitive_ann_ids.add(ann_xml_id)

        # Build ReferenceData elements first to preserve document-order xs:ID allocation
        ref_elems: list[ET.Element] = []
        for r_idx, ref in enumerate(ref_list):
            ref_scope = ref_scopes[r_idx]
            ref_elems.append(
                _build_reference_data_elem(
                    ref,
                    item_meta_by_oid=pre_item_meta_by_oid,
                    used_xml_ids=used_xml_ids,
                    preallocated_ar_ids=pool_ar_ids_by_ref[r_idx],
                    preallocated_sig_ids=pool_sig_ids_by_ref[r_idx],
                    preallocated_ann_ids=pool_ann_ids_by_ref[r_idx],
                    id_scope=ref_scope,
                    sensitive_oid_cache=sensitive_oid_cache,
                    allow_remove=allow_remove,
                    mask_phi=mask_phi,
                    registry=registry,
                )
            )
            _propagate_sensitive_ann_ids(ref_scope)

        with SpooledTemporaryFile(
            max_size=8 * 1024 * 1024,
            mode="w+",
            encoding="utf-8",
        ) as subj_spool:
            spooled_subject_count = 0
            spooled_needs_imednet_ns = False
            if subject_stream is not None:
                stream_scope = clin_scopes[0]
                stream_target_mdv = (
                    effective_clin_list[0].metadata_version_oid
                    if effective_clin_list
                    and effective_clin_list[0].metadata_version_oid in known_mdv_oids_set
                    else primary_mdv_oid
                )
                for subj in subject_stream:
                    if _should_skip_removed_node(subj.transaction_type, allow_remove=allow_remove):
                        continue
                    _scan_subject_into_archive_defs(
                        subj,
                        extra_events_by_mdv[stream_target_mdv],
                        extra_flags_by_mdv[stream_target_mdv],
                        allow_remove=allow_remove,
                    )
                    subj_elem = _build_subject_data_elem(
                        subj,
                        item_meta_by_oid=pre_item_meta_by_oid,
                        used_xml_ids=used_xml_ids,
                        id_scope=stream_scope,
                        sensitive_oid_cache=sensitive_oid_cache,
                        allow_remove=allow_remove,
                        mask_phi=mask_phi,
                        registry=registry,
                    )
                    if subj_elem is None:
                        continue
                    ET.indent(subj_elem, space=indent, level=2)
                    subj_xml = ET.tostring(subj_elem, encoding="unicode")
                    if f"{{{IMEDNET_NS}}}" in subj_xml or "imednet:" in subj_xml:
                        spooled_needs_imednet_ns = True
                    subj_spool.write(f"{indent * 2}{_strip_all_ns(subj_xml)}\n")
                    spooled_subject_count += 1
                _propagate_sensitive_ann_ids(stream_scope)
                subj_spool.seek(0)

            study_elem, item_meta_by_oid = _build_study_metadata_elem(
                dd,
                study_key=study_key,
                mdv_entries=mdv_entries,
                extra_events_by_mdv=extra_events_by_mdv,
                extra_flags_by_mdv=extra_flags_by_mdv,
                extra_refs_by_mdv=extra_refs_by_mdv,
            )
            study_serialized = ET.tostring(study_elem, encoding="unicode")
            needs_imednet_ns = (
                spooled_needs_imednet_ns
                or f"{{{IMEDNET_NS}}}" in str([el.attrib for el in study_elem.iter()])
                or "imednet:" in study_serialized
            )

            def _strip_redundant_ns(fragment: str) -> str:
                cleaned = fragment.replace(f' xmlns="{ODM_NS}"', "")
                if needs_imednet_ns:
                    cleaned = cleaned.replace(f' xmlns:imednet="{IMEDNET_NS}"', "")
                return cleaned

            _write_chunk(handle, "<?xml version='1.0' encoding='utf-8'?>\n", is_binary)

            root_attrs: list[tuple[str, str]] = [("xmlns", ODM_NS)]
            if needs_imednet_ns:
                root_attrs.append(("xmlns:imednet", IMEDNET_NS))
            root_attrs.extend(
                [
                    ("ODMVersion", eff_odm_ver),
                    ("FileType", eff_file_type),
                    ("FileOID", f_oid),
                    ("CreationDateTime", now_iso),
                ]
            )
            if eff_as_of:
                root_attrs.append(("AsOfDateTime", eff_as_of))
            if eff_originator:
                root_attrs.append(("Originator", eff_originator))
            if eff_source_sys:
                root_attrs.append(("SourceSystem", eff_source_sys))
            if eff_source_ver:
                root_attrs.append(("SourceSystemVersion", eff_source_ver))
            if eff_desc:
                root_attrs.append(("Description", eff_desc))

            attrs_str = " ".join(f'{k}="{_xml_escape_attr(v)}"' for k, v in root_attrs)
            _write_chunk(handle, f"<ODM {attrs_str}>\n", is_binary)

            ET.indent(study_elem, space=indent, level=1)
            _write_chunk(
                handle,
                f"{indent}{_strip_redundant_ns(ET.tostring(study_elem, encoding='unicode'))}\n",
                is_binary,
            )

            for admin in admin_list:
                admin_elem = _build_admin_data_elem(
                    admin,
                    default_study_oid=study_key,
                    default_mdv_oid=primary_mdv_oid,
                    mask_phi=mask_phi,
                    registry=registry,
                )
                ET.indent(admin_elem, space=indent, level=1)
                _write_chunk(
                    handle,
                    f"{indent}{_strip_redundant_ns(ET.tostring(admin_elem, encoding='unicode'))}\n",
                    is_binary,
                )

            for ref_elem in ref_elems:
                ET.indent(ref_elem, space=indent, level=1)
                _write_chunk(
                    handle,
                    f"{indent}{_strip_redundant_ns(ET.tostring(ref_elem, encoding='unicode'))}\n",
                    is_binary,
                )

            for c_idx, clin in enumerate(effective_clin_list):
                clin_scope = clin_scopes[c_idx]
                clin_study = _xml_escape_attr(clin.study_oid)
                clin_mdv = _xml_escape_attr(clin.metadata_version_oid)
                opened_clin = False

                def _ensure_clin_open(
                    c_study: str = clin_study,
                    c_mdv: str = clin_mdv,
                ) -> None:
                    nonlocal opened_clin
                    if not opened_clin:
                        opened_clin = True
                        _write_chunk(
                            handle,
                            f'{indent}<ClinicalData StudyOID="{c_study}" '
                            f'MetaDataVersionOID="{c_mdv}">\n',
                            is_binary,
                        )

                if c_idx == 0 and subject_stream is not None:
                    if spooled_subject_count > 0:
                        _ensure_clin_open()
                        while chunk := subj_spool.read(65536):
                            _write_chunk(handle, chunk, is_binary)
                else:
                    for subj in clin.subjects:
                        if _should_skip_removed_node(
                            subj.transaction_type, allow_remove=allow_remove
                        ):
                            continue
                        subj_elem = _build_subject_data_elem(
                            subj,
                            item_meta_by_oid=item_meta_by_oid,
                            used_xml_ids=used_xml_ids,
                            id_scope=clin_scope,
                            sensitive_oid_cache=sensitive_oid_cache,
                            allow_remove=allow_remove,
                            mask_phi=mask_phi,
                            registry=registry,
                        )
                        if subj_elem is None:
                            continue
                        _ensure_clin_open()
                        ET.indent(subj_elem, space=indent, level=2)
                        _write_chunk(
                            handle,
                            f"{indent * 2}"
                            f"{_strip_redundant_ns(ET.tostring(subj_elem, encoding='unicode'))}\n",
                            is_binary,
                        )
                    _propagate_sensitive_ann_ids(clin_scope)

                if clin.audit_records:
                    _ensure_clin_open()
                    ars_elem = ET.Element(f"{{{ODM_NS}}}AuditRecords")
                    for ar, pre_ar_id in zip(
                        clin.audit_records,
                        pool_ar_ids_by_clin[c_idx],
                        strict=True,
                    ):
                        _build_audit_record_elem(
                            ars_elem,
                            ar,
                            used_xml_ids=used_xml_ids,
                            preallocated_id=pre_ar_id,
                            mask_phi=mask_phi,
                            registry=registry,
                        )
                    ET.indent(ars_elem, space=indent, level=2)
                    _write_chunk(
                        handle,
                        f"{indent * 2}"
                        f"{_strip_redundant_ns(ET.tostring(ars_elem, encoding='unicode'))}\n",
                        is_binary,
                    )

                if clin.signatures:
                    _ensure_clin_open()
                    sigs_elem = ET.Element(f"{{{ODM_NS}}}Signatures")
                    for sig, pre_sig_id in zip(
                        clin.signatures,
                        pool_sig_ids_by_clin[c_idx],
                        strict=True,
                    ):
                        _build_signature_elem(
                            sigs_elem,
                            sig,
                            used_xml_ids=used_xml_ids,
                            preallocated_id=pre_sig_id,
                        )
                    ET.indent(sigs_elem, space=indent, level=2)
                    _write_chunk(
                        handle,
                        f"{indent * 2}"
                        f"{_strip_redundant_ns(ET.tostring(sigs_elem, encoding='unicode'))}\n",
                        is_binary,
                    )

                active_clin_anns = [
                    (ann, pre_ann_id)
                    for ann, pre_ann_id in zip(
                        clin.annotations,
                        pool_ann_ids_by_clin[c_idx],
                        strict=True,
                    )
                    if not _should_skip_removed_node(
                        ann.transaction_type, allow_remove=allow_remove
                    )
                ]
                if active_clin_anns:
                    _ensure_clin_open()
                    anns_elem = ET.Element(f"{{{ODM_NS}}}Annotations")
                    for ann, pre_ann_id in active_clin_anns:
                        ann_lookup_id = pre_ann_id if pre_ann_id is not None else ann.id
                        _build_annotation_elem(
                            anns_elem,
                            ann,
                            used_xml_ids=used_xml_ids,
                            preallocated_id=pre_ann_id,
                            allow_remove=allow_remove,
                            mask_phi=mask_phi,
                            mask_comment=bool(
                                (ann_lookup_id and ann_lookup_id in clin_scope.sensitive_ann_ids)
                                or _annotation_fingerprint(ann)
                                in clin_scope.sensitive_ann_fingerprints
                            ),
                            registry=registry,
                        )
                    ET.indent(anns_elem, space=indent, level=2)
                    _write_chunk(
                        handle,
                        f"{indent * 2}"
                        f"{_strip_redundant_ns(ET.tostring(anns_elem, encoding='unicode'))}\n",
                        is_binary,
                    )

                if opened_clin:
                    _write_chunk(handle, f"{indent}</ClinicalData>\n", is_binary)
                else:
                    _write_chunk(
                        handle,
                        f'{indent}<ClinicalData StudyOID="{clin_study}" '
                        f'MetaDataVersionOID="{clin_mdv}" />\n',
                        is_binary,
                    )

            _write_chunk(handle, "</ODM>\n", is_binary)

    if validate_xsd:
        from .cdisc_builders import validate_odm_xml

        with SpooledTemporaryFile(max_size=8 * 1024 * 1024, mode="w+b") as stage_spool:
            _emit_with_optional_subject_spool(stage_spool, True)
            stage_spool.seek(0)
            xml_bytes = stage_spool.read()
        xsd_errors = validate_odm_xml(xml_bytes)
        if xsd_errors:
            raise ValueError(f"ODM XML failed XSD validation: {'; '.join(xsd_errors)}")
        if isinstance(target, (str, Path)):
            dest = Path(target)
            dest.parent.mkdir(parents=True, exist_ok=True)
            with dest.open("w", encoding="utf-8") as fh:
                fh.write(xml_bytes.decode("utf-8"))
            return
        mode = getattr(target, "mode", "")
        is_bin = "b" in mode or isinstance(target, BinaryIO)
        _write_chunk(target, xml_bytes.decode("utf-8"), is_bin)
        return

    if isinstance(target, (str, Path)):
        dest = Path(target)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with dest.open("w", encoding="utf-8") as fh:
            _emit_with_optional_subject_spool(fh, False)
        return

    mode = getattr(target, "mode", "")
    is_bin = "b" in mode or isinstance(target, BinaryIO)
    _emit_with_optional_subject_spool(target, is_bin)


def to_odm_xml(
    datadict: DataDictionary | OdmArchive,
    *,
    file_oid: str | None = None,
    creation_datetime: str | None = None,
    meta_data_version_oid: str = "MDV.001",
    meta_data_version_name: str | None = None,
    indent: str = "  ",
    odm_version: str | None = None,
    file_type: str | None = None,
    originator: str | None = None,
    source_system: str | None = None,
    source_system_version: str | None = None,
    admin_data: Sequence[OdmAdminData] = (),
    reference_data: Sequence[OdmReferenceData] = (),
    clinical_data: Sequence[OdmClinicalData] = (),
    mask_phi: bool = True,
    custom_phi_keys: Collection[str] | None = None,
    validate_xsd: bool = True,
) -> str:
    """Serialize DataDictionary or OdmArchive to CDISC ODM 1.3 / 1.3.2 XML format.

    This function does not mutate the input DataDictionary or OdmArchive instance.
    """
    buf = StringIO()
    write_odm_xml_stream(
        datadict,
        buf,
        file_oid=file_oid,
        creation_datetime=creation_datetime,
        meta_data_version_oid=meta_data_version_oid,
        meta_data_version_name=meta_data_version_name,
        indent=indent,
        odm_version=odm_version,
        file_type=file_type,
        originator=originator,
        source_system=source_system,
        source_system_version=source_system_version,
        admin_data=admin_data,
        reference_data=reference_data,
        clinical_data=clinical_data,
        mask_phi=mask_phi,
        custom_phi_keys=custom_phi_keys,
        validate_xsd=validate_xsd,
    )
    return buf.getvalue()


def to_odm_file(
    datadict: DataDictionary | OdmArchive,
    file_path: Path | str,
    *,
    file_oid: str | None = None,
    creation_datetime: str | None = None,
    meta_data_version_oid: str = "MDV.001",
    meta_data_version_name: str | None = None,
    indent: str = "  ",
    odm_version: str | None = None,
    file_type: str | None = None,
    originator: str | None = None,
    source_system: str | None = None,
    source_system_version: str | None = None,
    admin_data: Sequence[OdmAdminData] = (),
    reference_data: Sequence[OdmReferenceData] = (),
    clinical_data: Sequence[OdmClinicalData] = (),
    mask_phi: bool = True,
    custom_phi_keys: Collection[str] | None = None,
    validate_xsd: bool = True,
) -> None:
    """Write CDISC ODM 1.3 / 1.3.2 XML content to a UTF-8 encoded file."""
    write_odm_xml_stream(
        datadict,
        file_path,
        file_oid=file_oid,
        creation_datetime=creation_datetime,
        meta_data_version_oid=meta_data_version_oid,
        meta_data_version_name=meta_data_version_name,
        indent=indent,
        odm_version=odm_version,
        file_type=file_type,
        originator=originator,
        source_system=source_system,
        source_system_version=source_system_version,
        admin_data=admin_data,
        reference_data=reference_data,
        clinical_data=clinical_data,
        mask_phi=mask_phi,
        custom_phi_keys=custom_phi_keys,
        validate_xsd=validate_xsd,
    )


__all__ = [
    "sort_data_dictionary",
    "to_file",
    "to_json",
    "to_odm_file",
    "to_odm_xml",
    "write_odm_xml_stream",
]
