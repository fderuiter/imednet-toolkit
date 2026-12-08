"""JSON Schema generation and validation for iMednet Data Dictionary."""

from __future__ import annotations

import contextlib
import json
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from .exchange import OdmArchive, OdmFormData, OdmItemGroupData, OdmSignature
from .logic import (
    LogicTreeEvaluator,
    _is_dmy_variable,
    _parse_comparable_temporal,
    _to_finite_float,
    extract_variable_constraints,
    parse_logic_xml,
)
from .models import BusinessLogicRule, DataDictionary, Form, Variable
from .normalize import _is_file_target, _safe_is_file, normalize_form_id

SCHEMA_PATH = Path(__file__).parent / "resources" / "data-dictionary-1.0.0.schema.json"
_RULE_VALIDATOR = LogicTreeEvaluator()
_API_PARTIAL_METADATA_NOTICE = (
    "Business logic rules and choices, required variable policies, and numeric or length "
    "bounds are not exposed by the standard REST API (/variables) and require an offline "
    "CSV, CDISC ODM XML, or REDCap data dictionary export. Forms and variables loaded "
    "successfully."
)

__all__ = [
    "SCHEMA_PATH",
    "_is_file_target",
    "_safe_is_file",
    "get_schema",
    "validate",
    "validate_odm_archive",
]


def _validate_rule_list(
    rules: list[BusinessLogicRule],
    loc_prefix: str,
) -> list[str]:
    errors: list[str] = []
    for idx, rule in enumerate(rules):
        rule_label = str(rule.name or rule.id or f"index {idx}")
        for issue in _RULE_VALIDATOR.validate_rule_regex_patterns(rule):
            errors.append(f"[{loc_prefix}.{idx}.logic] Rule '{rule_label}': {issue}")
    return errors


def _validate_business_logic_regexes(dd: DataDictionary) -> list[str]:
    errors: list[str] = []
    for form_idx, form in enumerate(dd.forms):
        errors.extend(_validate_rule_list(form.businessLogic, f"forms.{form_idx}.businessLogic"))
    errors.extend(_validate_rule_list(dd.unassignedBusinessLogic, "unassignedBusinessLogic"))
    return errors


def get_schema() -> dict[str, Any]:
    """Generate or retrieve the canonical JSON Schema for DataDictionary.

    Returns:
        JSON Schema dictionary.
    """
    schema = DataDictionary.model_json_schema()
    schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
    schema["title"] = "iMednet Data Dictionary Schema"
    schema["version"] = "1.0.0"
    required = list(schema.get("required", []))
    if "forms" not in required:
        required.append("forms")
    schema["required"] = required
    return schema


_SCHEMA_COND_REF_KEYS = (
    "variable",
    "@variable",
    "field",
    "@field",
    "target",
    "@target",
    "item",
    "@item",
    "compareVariable",
    "@compareVariable",
)


def _collect_condition_nodes(node: Any) -> list[dict[str, Any]]:
    """Collect atomic condition dicts from a parsed BusinessLogicRule logic AST."""
    found: list[dict[str, Any]] = []
    if isinstance(node, list):
        for item in node:
            found.extend(_collect_condition_nodes(item))
        return found
    if not isinstance(node, dict):
        return found
    if any(k in node for k in _SCHEMA_COND_REF_KEYS):
        found.append(node)
    for key, val in node.items():
        if key in ("actions", "action", "then", "formalExpressions", "aliases"):
            continue
        if isinstance(val, (dict, list)):
            found.extend(_collect_condition_nodes(val))
    return found


def _validate_rule_semantics(
    rule: BusinessLogicRule,
    loc_prefix: str,
    *,
    container_form_key: str | None,
    forms_by_key: dict[str, Form],
    vars_by_form: dict[str, set[str]],
    seen_rule_ids: set[str],
    errors: list[str],
) -> None:
    """Check duplicate rule IDs and broken form/variable references on a rule."""
    if rule.id is not None and str(rule.id).strip():
        rid = str(rule.id).strip()
        if rid in seen_rule_ids:
            errors.append(f"[{loc_prefix}.id] Duplicate business logic rule id '{rid}'")
        else:
            seen_rule_ids.add(rid)

    rule_form = rule.form.strip() if isinstance(rule.form, str) and rule.form.strip() else None
    if rule_form is not None:
        if rule_form not in forms_by_key:
            errors.append(
                f"[{loc_prefix}.form] Broken reference: form '{rule_form}' does not exist"
            )
        elif container_form_key is not None and rule_form != container_form_key:
            errors.append(
                f"[{loc_prefix}.form] Rule form '{rule_form}' does not match parent form "
                f"'{container_form_key}'"
            )

    logic_dict: dict[str, Any] | None = rule.logic if isinstance(rule.logic, dict) else None
    if logic_dict is None:
        broken_marker = (
            rule.extraAttributes.get("malformedLogicXml")
            or rule.extraAttributes.get("logicXmlError")
            or rule.extraAttributes.get("brokenLogicXml")
        )
        if isinstance(rule.logicRawXml, str) and rule.logicRawXml.strip():
            try:
                parsed_raw = parse_logic_xml(rule.logicRawXml)
                if isinstance(parsed_raw, dict):
                    logic_dict = parsed_raw
            except ValueError as exc:
                errors.append(f"[{loc_prefix}.logicRawXml] {exc}")
                return
        elif broken_marker:
            marker_msg = (
                broken_marker if isinstance(broken_marker, str) else "Malformed business logic XML"
            )
            errors.append(f"[{loc_prefix}.logic] {marker_msg}")
            return

    if not isinstance(logic_dict, dict) or logic_dict.get("odmElement"):
        return

    default_form = rule_form or container_form_key
    for cond in _collect_condition_nodes(logic_dict.get("conditions", logic_dict)):
        for ref_key in _SCHEMA_COND_REF_KEYS:
            raw_ref = cond.get(ref_key)
            if not isinstance(raw_ref, str) or not raw_ref.strip():
                continue
            is_compare = ref_key.lstrip("@") == "compareVariable"
            explicit_form = (
                (cond.get("form") or cond.get("@form"))
                if not is_compare
                else (cond.get("compareForm") or cond.get("@compareForm") or None)
            )
            explicit_fk = (
                str(explicit_form).strip()
                if isinstance(explicit_form, str) and explicit_form.strip()
                else None
            )
            ref_var, ref_fk, _ = LogicTreeEvaluator._resolve_scoped_variable(
                raw_ref.strip(),
                explicit_fk,
                None,
            )
            target_fk = explicit_fk or ref_fk or default_form
            if target_fk is not None:
                if target_fk not in forms_by_key:
                    errors.append(
                        f"[{loc_prefix}.logic] Broken reference: form '{target_fk}' "
                        f"referenced by '{raw_ref}' does not exist"
                    )
                else:
                    defined_vars = vars_by_form[target_fk]
                    if (
                        defined_vars
                        and ref_var not in defined_vars
                        and raw_ref.strip() not in defined_vars
                    ):
                        errors.append(
                            f"[{loc_prefix}.logic] Broken reference: variable '{ref_var}' "
                            f"is not defined on form '{target_fk}'"
                        )


def _validate_variable_semantics(
    var: Variable,
    v_loc: str,
    *,
    seen_vars: set[str],
    container_label: str,
    errors: list[str],
    vars_bucket: set[str] | None = None,
) -> None:
    """Validate duplicate variableName/choiceValue and inverted numeric/length/temporal bounds."""
    vn = var.variableName.strip()
    if vn in seen_vars:
        errors.append(f"[{v_loc}.variableName] Duplicate variableName '{vn}' on {container_label}")
    else:
        seen_vars.add(vn)
        if vars_bucket is not None:
            vars_bucket.add(vn)

    seen_choices: set[str] = set()
    for c_idx, choice in enumerate(var.choices):
        cv = choice.choiceValue
        if cv in seen_choices:
            errors.append(
                f"[{v_loc}.choices.{c_idx}.choiceValue] Duplicate choiceValue '{cv}' "
                f"on variable '{vn}'"
            )
        else:
            seen_choices.add(cv)

    constraints = extract_variable_constraints(var)
    allow_dmy = _is_dmy_variable(var)
    for severity in ("Hard", "Soft"):
        sev_min_num: float | None = None
        sev_max_num: float | None = None
        sev_min_dt: datetime | None = None
        sev_max_dt: datetime | None = None
        sev_min_temporal: str | None = None
        sev_max_temporal: str | None = None
        for rc in constraints.range_checks:
            if rc.soft_hard != severity or len(rc.check_values) != 1:
                continue
            raw_val = rc.check_values[0]
            num_bound = _to_finite_float(raw_val)
            if num_bound is not None:
                if rc.comparator in {"GE", "GT"}:
                    sev_min_num = num_bound if sev_min_num is None else max(sev_min_num, num_bound)
                elif rc.comparator in {"LE", "LT"}:
                    sev_max_num = num_bound if sev_max_num is None else min(sev_max_num, num_bound)
            else:
                dt_bound = _parse_comparable_temporal(raw_val, allow_dmy=allow_dmy)
                if dt_bound is not None:
                    if rc.comparator in {"GE", "GT"}:
                        if sev_min_dt is None or dt_bound > sev_min_dt:
                            sev_min_dt = dt_bound
                            sev_min_temporal = raw_val
                    elif rc.comparator in {"LE", "LT"} and (
                        sev_max_dt is None or dt_bound < sev_max_dt
                    ):
                        sev_max_dt = dt_bound
                        sev_max_temporal = raw_val
        if sev_min_num is not None and sev_max_num is not None and sev_min_num > sev_max_num:
            errors.append(
                f"[{v_loc}] Inverted numeric bounds on variable '{vn}': "
                f"minValue ({sev_min_num}) > maxValue ({sev_max_num})"
            )
        if sev_min_dt is not None and sev_max_dt is not None and sev_min_dt > sev_max_dt:
            errors.append(
                f"[{v_loc}] Inverted temporal bounds on variable '{vn}': "
                f"min ({sev_min_temporal}) > max ({sev_max_temporal})"
            )
    if (
        constraints.min_length is not None
        and constraints.max_length is not None
        and constraints.min_length > constraints.max_length
    ):
        errors.append(
            f"[{v_loc}] Inverted length bounds on variable '{vn}': "
            f"minLength ({constraints.min_length}) > maxLength ({constraints.max_length})"
        )


def _validate_semantics(dd: DataDictionary) -> list[str]:
    """Validate duplicate keys, broken references, loader warnings, and inverted variable bounds."""
    errors: list[str] = []
    for w_idx, warn_msg in enumerate(dd.metadata.validationWarnings):
        cleaned_warn = str(warn_msg).strip()
        if not cleaned_warn:
            continue
        if dd.metadata.source == "api" and cleaned_warn == _API_PARTIAL_METADATA_NOTICE:
            continue
        errors.append(f"[metadata.validationWarnings.{w_idx}] {cleaned_warn}")

    forms_by_key: dict[str, Form] = {}
    vars_by_form: dict[str, set[str]] = {}
    seen_form_ids: dict[str, str] = {}
    known_codelist_oids: set[str] = set()

    for cl_idx, cl in enumerate(dd.codeLists):
        cl_oid = cl.oid.strip()
        if cl_oid in known_codelist_oids:
            errors.append(f"[codeLists.{cl_idx}.oid] Duplicate CodeList oid '{cl_oid}'")
        elif cl_oid:
            known_codelist_oids.add(cl_oid)
        seen_cl_choices: set[str] = set()
        for c_idx, choice in enumerate(cl.choices):
            if choice.choiceValue in seen_cl_choices:
                errors.append(
                    f"[codeLists.{cl_idx}.choices.{c_idx}.choiceValue] "
                    f"Duplicate choiceValue '{choice.choiceValue}' on CodeList '{cl_oid}'"
                )
            else:
                seen_cl_choices.add(choice.choiceValue)

    # Pass 1: Check duplicate formKeys, formIds, variableNames, choiceValues, and inverted bounds
    for f_idx, form in enumerate(dd.forms):
        fk = form.formKey.strip()
        if fk in forms_by_key:
            errors.append(f"[forms.{f_idx}.formKey] Duplicate formKey '{fk}'")
        else:
            forms_by_key[fk] = form
            vars_by_form[fk] = set()

        norm_fid = normalize_form_id(form.formId, fk)
        if norm_fid is not None:
            fid_key = str(norm_fid)
            if fid_key in seen_form_ids:
                errors.append(
                    f"[forms.{f_idx}.formId] Duplicate formId '{fid_key}' "
                    f"(already used by form '{seen_form_ids[fid_key]}')"
                )
            else:
                seen_form_ids[fid_key] = fk

        seen_form_ig_oids: set[str] = set()
        for g_idx, ig in enumerate(form.itemGroups):
            ig_oid = ig.oid.strip()
            if ig_oid in seen_form_ig_oids:
                errors.append(
                    f"[forms.{f_idx}.itemGroups.{g_idx}.oid] "
                    f"Duplicate ItemGroup oid '{ig_oid}' on form '{fk}'"
                )
            elif ig_oid:
                seen_form_ig_oids.add(ig_oid)

        seen_vars: set[str] = set()
        for v_idx, var in enumerate(form.variables):
            _validate_variable_semantics(
                var,
                f"forms.{f_idx}.variables.{v_idx}",
                seen_vars=seen_vars,
                container_label=f"form '{fk}'",
                errors=errors,
                vars_bucket=vars_by_form.get(fk),
            )
            if (
                dd.codeLists
                and var.codeListOid
                and var.codeListOid.strip()
                and var.codeListOid.strip() not in known_codelist_oids
            ):
                errors.append(
                    f"[forms.{f_idx}.variables.{v_idx}.codeListOid] "
                    f"Broken reference: CodeList '{var.codeListOid.strip()}' does not exist"
                )

    seen_ref_ig_oids: set[str] = set()
    for rg_idx, ref_ig in enumerate(dd.referenceItemGroups):
        rg_oid = ref_ig.oid.strip()
        if rg_oid in seen_ref_ig_oids:
            errors.append(
                f"[referenceItemGroups.{rg_idx}.oid] Duplicate ReferenceData ItemGroup oid '{rg_oid}'"
            )
        elif rg_oid:
            seen_ref_ig_oids.add(rg_oid)
        seen_rg_vars: set[str] = set()
        for rv_idx, rvar in enumerate(ref_ig.variables):
            _validate_variable_semantics(
                rvar,
                f"referenceItemGroups.{rg_idx}.variables.{rv_idx}",
                seen_vars=seen_rg_vars,
                container_label=f"referenceItemGroup '{rg_oid}'",
                errors=errors,
            )
            if (
                dd.codeLists
                and rvar.codeListOid
                and rvar.codeListOid.strip()
                and rvar.codeListOid.strip() not in known_codelist_oids
            ):
                errors.append(
                    f"[referenceItemGroups.{rg_idx}.variables.{rv_idx}.codeListOid] "
                    f"Broken reference: CodeList '{rvar.codeListOid.strip()}' does not exist"
                )

    # Collect all known rule IDs for OID reference checks
    all_rule_ids: set[str] = set()
    for form in dd.forms:
        for rule in form.businessLogic:
            if rule.id is not None and str(rule.id).strip():
                all_rule_ids.add(str(rule.id).strip())
    for rule in dd.unassignedBusinessLogic:
        if rule.id is not None and str(rule.id).strip():
            all_rule_ids.add(str(rule.id).strip())

    # Pass 2: Validate rules and cross-entity references
    seen_rule_ids: set[str] = set()
    for f_idx, form in enumerate(dd.forms):
        fk = form.formKey.strip()
        f_cond = form.extraAttributes.get("collectionExceptionConditionOid")
        if isinstance(f_cond, str) and f_cond.strip() and f_cond.strip() not in all_rule_ids:
            errors.append(
                f"[forms.{f_idx}.extraAttributes.collectionExceptionConditionOid] "
                f"Broken reference: condition '{f_cond.strip()}' does not exist"
            )
        for g_idx, ig in enumerate(form.itemGroups):
            if (
                ig.collectionExceptionConditionOid
                and ig.collectionExceptionConditionOid.strip()
                and ig.collectionExceptionConditionOid.strip() not in all_rule_ids
            ):
                errors.append(
                    f"[forms.{f_idx}.itemGroups.{g_idx}.collectionExceptionConditionOid] "
                    f"Broken reference: condition '{ig.collectionExceptionConditionOid.strip()}' does not exist"
                )
        for v_idx, var in enumerate(form.variables):
            v_loc = f"forms.{f_idx}.variables.{v_idx}.extraAttributes"
            m_oid = var.extraAttributes.get("methodOid")
            if isinstance(m_oid, str) and m_oid.strip() and m_oid.strip() not in all_rule_ids:
                errors.append(
                    f"[{v_loc}.methodOid] Broken reference: method '{m_oid.strip()}' does not exist"
                )
            c_oid = var.extraAttributes.get("collectionExceptionConditionOid")
            if isinstance(c_oid, str) and c_oid.strip() and c_oid.strip() not in all_rule_ids:
                errors.append(
                    f"[{v_loc}.collectionExceptionConditionOid] "
                    f"Broken reference: condition '{c_oid.strip()}' does not exist"
                )
        for r_idx, rule in enumerate(form.businessLogic):
            _validate_rule_semantics(
                rule,
                f"forms.{f_idx}.businessLogic.{r_idx}",
                container_form_key=fk,
                forms_by_key=forms_by_key,
                vars_by_form=vars_by_form,
                seen_rule_ids=seen_rule_ids,
                errors=errors,
            )

    for rg_idx, ref_ig in enumerate(dd.referenceItemGroups):
        if (
            ref_ig.collectionExceptionConditionOid
            and ref_ig.collectionExceptionConditionOid.strip()
            and ref_ig.collectionExceptionConditionOid.strip() not in all_rule_ids
        ):
            errors.append(
                f"[referenceItemGroups.{rg_idx}.collectionExceptionConditionOid] "
                f"Broken reference: condition '{ref_ig.collectionExceptionConditionOid.strip()}' does not exist"
            )
        for rv_idx, rvar in enumerate(ref_ig.variables):
            rv_loc = f"referenceItemGroups.{rg_idx}.variables.{rv_idx}.extraAttributes"
            m_oid = rvar.extraAttributes.get("methodOid")
            if isinstance(m_oid, str) and m_oid.strip() and m_oid.strip() not in all_rule_ids:
                errors.append(
                    f"[{rv_loc}.methodOid] Broken reference: method '{m_oid.strip()}' does not exist"
                )
            c_oid = rvar.extraAttributes.get("collectionExceptionConditionOid")
            if isinstance(c_oid, str) and c_oid.strip() and c_oid.strip() not in all_rule_ids:
                errors.append(
                    f"[{rv_loc}.collectionExceptionConditionOid] "
                    f"Broken reference: condition '{c_oid.strip()}' does not exist"
                )

    for r_idx, rule in enumerate(dd.unassignedBusinessLogic):
        _validate_rule_semantics(
            rule,
            f"unassignedBusinessLogic.{r_idx}",
            container_form_key=None,
            forms_by_key=forms_by_key,
            vars_by_form=vars_by_form,
            seen_rule_ids=seen_rule_ids,
            errors=errors,
        )

    visits = dd.metadata.extraAttributes.get("visits")
    visit_oids: set[str] = set()
    if isinstance(visits, list):
        for vis_idx, visit in enumerate(visits):
            if not isinstance(visit, dict):
                continue
            v_oid = str(visit.get("oid") or "").strip()
            if v_oid:
                if v_oid in visit_oids:
                    errors.append(
                        f"[metadata.extraAttributes.visits.{vis_idx}.oid] "
                        f"Duplicate visit oid '{v_oid}'"
                    )
                else:
                    visit_oids.add(v_oid)
            v_forms = visit.get("forms")
            if isinstance(v_forms, list):
                for vf_idx, vf in enumerate(v_forms):
                    if not isinstance(vf, dict):
                        continue
                    ref_fk = str(vf.get("formOid") or "").strip()
                    if ref_fk and ref_fk not in forms_by_key:
                        errors.append(
                            f"[metadata.extraAttributes.visits.{vis_idx}.forms.{vf_idx}.formOid] "
                            f"Broken reference: form '{ref_fk}' does not exist"
                        )

    proto = dd.metadata.extraAttributes.get("protocol")
    if isinstance(proto, dict) and isinstance(visits, list):
        se_refs = proto.get("studyEventRefs")
        if isinstance(se_refs, list):
            for se_idx, se_ref in enumerate(se_refs):
                if not isinstance(se_ref, dict):
                    continue
                se_oid = str(se_ref.get("studyEventOid") or "").strip()
                if se_oid and se_oid not in visit_oids:
                    errors.append(
                        f"[metadata.extraAttributes.protocol.studyEventRefs.{se_idx}.studyEventOid] "
                        f"Broken reference: study event '{se_oid}' does not exist"
                    )

    return errors


def _parse_json_validation_source(source: str | Path) -> tuple[Any, str | None]:
    """Load JSON from a file path or JSON string, returning ``(data, error_message)``."""
    path_obj = Path(source)
    if _is_file_target(source):
        if not _safe_is_file(path_obj):
            return None, f"FileNotFoundError: Target file '{source}' does not exist"
        try:
            return json.loads(path_obj.read_text(encoding="utf-8")), None
        except Exception as exc:
            return None, f"Failed to read JSON file '{source}': {exc}"
    if _safe_is_file(path_obj):
        try:
            return json.loads(path_obj.read_text(encoding="utf-8")), None
        except Exception as exc:
            return None, f"Failed to read JSON file '{source}': {exc}"
    try:
        return json.loads(str(source)), None
    except Exception as exc:
        return None, f"Failed to parse JSON string: {exc}"


def validate(
    target: dict[str, Any] | str | Path | DataDictionary,
    schema: dict[str, Any] | None = None,
) -> list[str]:
    """Validate a data dictionary against the canonical model or an optional JSON schema.

    Args:
        target: DataDictionary instance, dict, JSON string, or path to JSON file.
        schema: Optional JSON Schema to validate against via jsonschema.

    Returns:
        List of error strings (empty if valid).
    """
    errors: list[str] = []

    # 1. Load target to dict/object
    data: Any
    if isinstance(target, DataDictionary):
        data = target.model_dump(mode="json")
    elif isinstance(target, str | Path):
        data, load_err = _parse_json_validation_source(target)
        if load_err is not None:
            return [load_err]
    elif isinstance(target, dict):
        data = target
    else:
        return [f"Unsupported target type for validation: {type(target)}"]

    # 2. If a custom JSON schema is provided, validate via jsonschema if available
    if schema is not None:
        try:
            import jsonschema

            validator = jsonschema.Draft202012Validator(schema)
            for err in validator.iter_errors(data):
                loc = ".".join(str(p) for p in err.absolute_path)
                prefix = f"[{loc}] " if loc else ""
                errors.append(f"{prefix}{err.message}")
            if not errors:
                with contextlib.suppress(ValidationError):
                    dd_checked = DataDictionary.model_validate(data)
                    errors.extend(_validate_business_logic_regexes(dd_checked))
                    errors.extend(_validate_semantics(dd_checked))
            return errors
        except ImportError:
            errors.append(
                "jsonschema library is not installed; falling back to Pydantic model validation."
            )

    # 3. Model validation via Pydantic
    if not isinstance(target, DataDictionary) and isinstance(data, dict) and "forms" not in data:
        errors.append("[forms] Field required")

    try:
        dd = DataDictionary.model_validate(data)
    except ValidationError as val_err:
        for err in val_err.errors():
            loc = ".".join(str(p) for p in err.get("loc", ()))
            msg = err.get("msg", "Validation error")
            errors.append(f"[{loc}] {msg}")
        return errors

    if errors:
        return errors

    # 4. Regex safety and semantic validation (duplicate keys, broken references, inverted bounds)
    errors.extend(_validate_business_logic_regexes(dd))
    errors.extend(_validate_semantics(dd))
    return errors


def _check_odm_signature_ref(
    sig: OdmSignature | None,
    loc: str,
    defined_sig_oids: set[str],
    errors: list[str],
) -> None:
    if sig is None:
        return
    if sig.signature_oid not in defined_sig_oids:
        errors.append(
            f"[{loc}.signatureOID] Broken reference: signatureOID '{sig.signature_oid}' "
            "does not exist in adminData.signatureDefs"
        )


def _check_odm_item_group_signatures(
    item_groups: tuple[OdmItemGroupData, ...],
    loc_prefix: str,
    defined_sig_oids: set[str],
    errors: list[str],
) -> None:
    for ig_idx, ig in enumerate(item_groups):
        ig_loc = f"{loc_prefix}.{ig_idx}"
        _check_odm_signature_ref(ig.signature, f"{ig_loc}.signature", defined_sig_oids, errors)
        for item_idx, item in enumerate(ig.items):
            _check_odm_signature_ref(
                item.signature,
                f"{ig_loc}.items.{item_idx}.signature",
                defined_sig_oids,
                errors,
            )


def _check_odm_form_signatures(
    forms: tuple[OdmFormData, ...],
    loc_prefix: str,
    defined_sig_oids: set[str],
    errors: list[str],
) -> None:
    for f_idx, fd in enumerate(forms):
        f_loc = f"{loc_prefix}.{f_idx}"
        _check_odm_signature_ref(fd.signature, f"{f_loc}.signature", defined_sig_oids, errors)
        _check_odm_item_group_signatures(
            fd.item_groups, f"{f_loc}.itemGroups", defined_sig_oids, errors
        )


def _validate_odm_archive_signature_refs(archive: OdmArchive) -> list[str]:
    """Verify every referenced ``OdmSignature.signature_oid`` exists in ``admin_data``."""
    defined_sig_oids = {
        sdef.oid for admin in archive.admin_data for sdef in admin.signature_defs if sdef.oid
    }
    errors: list[str] = []
    for c_idx, cd in enumerate(archive.clinical_data):
        c_loc = f"clinicalData.{c_idx}"
        for s_idx, sig in enumerate(cd.signatures):
            _check_odm_signature_ref(sig, f"{c_loc}.signatures.{s_idx}", defined_sig_oids, errors)
        for subj_idx, subj in enumerate(cd.subjects):
            subj_loc = f"{c_loc}.subjects.{subj_idx}"
            _check_odm_signature_ref(
                subj.signature, f"{subj_loc}.signature", defined_sig_oids, errors
            )
            for se_idx, se in enumerate(subj.study_events):
                se_loc = f"{subj_loc}.studyEvents.{se_idx}"
                _check_odm_signature_ref(
                    se.signature, f"{se_loc}.signature", defined_sig_oids, errors
                )
                _check_odm_form_signatures(se.forms, f"{se_loc}.forms", defined_sig_oids, errors)
            _check_odm_form_signatures(subj.forms, f"{subj_loc}.forms", defined_sig_oids, errors)
    for r_idx, ref in enumerate(archive.reference_data):
        r_loc = f"referenceData.{r_idx}"
        for s_idx, sig in enumerate(ref.signatures):
            _check_odm_signature_ref(sig, f"{r_loc}.signatures.{s_idx}", defined_sig_oids, errors)
        _check_odm_item_group_signatures(
            ref.item_groups, f"{r_loc}.itemGroups", defined_sig_oids, errors
        )
    return errors


def validate_odm_archive(
    target: dict[str, Any] | str | Path | OdmArchive,
    schema: dict[str, Any] | None = None,
) -> list[str]:
    """Validate an :class:`OdmArchive` instance, dict, JSON string, or JSON file.

    Validates the canonical ``OdmArchive`` model structure, validates
    ``archive.data_dictionary`` and every entry in ``archive.metadata_versions``
    via :func:`validate`, and verifies that all referenced ``signatureOID`` values
    exist in ``adminData.signatureDefs``.

    Args:
        target: ``OdmArchive`` instance, dict, JSON string, or path to JSON file.
        schema: Optional JSON Schema applied to nested ``DataDictionary`` payloads.

    Returns:
        List of error strings (empty if valid).
    """
    archive: OdmArchive
    if isinstance(target, OdmArchive):
        archive = target
    else:
        data: Any
        if isinstance(target, str | Path):
            data, load_err = _parse_json_validation_source(target)
            if load_err is not None:
                return [load_err]
        elif isinstance(target, dict):
            data = target
        else:
            return [f"Unsupported target type for ODM archive validation: {type(target)}"]

        try:
            archive = OdmArchive.model_validate(data)
        except ValidationError as val_err:
            errors: list[str] = []
            for err in val_err.errors():
                loc = ".".join(str(p) for p in err.get("loc", ()))
                msg = err.get("msg", "Validation error")
                errors.append(f"[{loc}] {msg}" if loc else msg)
            return errors

    errors = []
    for dd_err in validate(archive.data_dictionary, schema=schema):
        errors.append(f"[dataDictionary] {dd_err}")

    for mdv_idx, mdv in enumerate(archive.metadata_versions):
        for mdv_err in validate(mdv.data_dictionary, schema=schema):
            errors.append(f"[metaDataVersions.{mdv_idx}.dataDictionary] {mdv_err}")

    errors.extend(_validate_odm_archive_signature_refs(archive))
    return errors
