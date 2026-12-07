"""Structural comparison and diffing for DataDictionary instances."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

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
from .normalize import normalize_form_id, normalize_form_type, normalize_variable_type


@dataclass
class DiffItem:
    """A single change item."""

    action: str  # "added", "removed", "modified"
    path: str
    old_value: Any = None
    new_value: Any = None

    def to_dict(self) -> dict[str, Any]:
        """Convert diff item to dict."""
        res: dict[str, Any] = {"action": self.action, "path": self.path}
        if self.action == "modified":
            res["old"] = self.old_value
            res["new"] = self.new_value
        elif self.action == "added":
            res["new"] = self.new_value
        elif self.action == "removed":
            res["old"] = self.old_value
        return res


@dataclass
class DiffReport:
    """Structural diff report between two DataDictionary models."""

    items: list[DiffItem] = field(default_factory=list)

    @property
    def has_changes(self) -> bool:
        """Return True if any changes exist between the two dictionaries."""
        return len(self.items) > 0

    def add(self, action: str, path: str, old_val: Any = None, new_val: Any = None) -> None:
        """Add a diff item."""
        self.items.append(DiffItem(action=action, path=path, old_value=old_val, new_value=new_val))

    def to_dict(self) -> dict[str, Any]:
        """Convert report to a dictionary."""
        return {
            "has_changes": self.has_changes,
            "total_changes": len(self.items),
            "changes": [item.to_dict() for item in self.items],
        }

    def to_json(self, *, indent: int = 2) -> str:
        """Convert report to formatted JSON."""
        return json.dumps(self.to_dict(), indent=indent) + "\n"

    def to_text(self) -> str:
        """Convert report to human-readable text."""
        if not self.has_changes:
            return "No differences found between data dictionaries.\n"

        lines = [f"Data Dictionary Diff ({len(self.items)} changes):"]
        for item in self.items:
            if item.action == "added":
                lines.append(f"  + [Added]    {item.path}: {item.new_value}")
            elif item.action == "removed":
                lines.append(f"  - [Removed]  {item.path}: {item.old_value}")
            elif item.action == "modified":
                lines.append(
                    f"  ~ [Modified] {item.path}: '{item.old_value}' -> '{item.new_value}'"
                )
        return "\n".join(lines) + "\n"

    def to_markdown(self) -> str:
        """Convert report to Markdown."""
        if not self.has_changes:
            return "### Data Dictionary Diff\n\nNo differences found.\n"

        lines = [
            "### Data Dictionary Diff",
            f"\nTotal changes: **{len(self.items)}**\n",
            "| Action | Path | Old Value | New Value |",
            "| :--- | :--- | :--- | :--- |",
        ]
        for item in self.items:
            action_badge = {
                "added": "🟢 Added",
                "removed": "🔴 Removed",
                "modified": "🟡 Modified",
            }.get(item.action, item.action)
            old_str = (
                ""
                if item.old_value is None
                else str(item.old_value).replace("|", "\\|").replace("\r", "").replace("\n", " ")
            )
            new_str = (
                ""
                if item.new_value is None
                else str(item.new_value).replace("|", "\\|").replace("\r", "").replace("\n", " ")
            )
            lines.append(f"| {action_badge} | `{item.path}` | {old_str} | {new_str} |")
        return "\n".join(lines) + "\n"


def _compare_extra_attributes(
    old_extra: dict[str, Any],
    new_extra: dict[str, Any],
    path_prefix: str,
    report: DiffReport,
) -> None:
    all_keys = sorted(set(old_extra.keys()) | set(new_extra.keys()))
    for k in all_keys:
        if k not in old_extra:
            report.add("added", f"{path_prefix}.{k}", new_val=new_extra[k])
        elif k not in new_extra:
            report.add("removed", f"{path_prefix}.{k}", old_val=old_extra[k])
        elif old_extra[k] != new_extra[k]:
            report.add("modified", f"{path_prefix}.{k}", old_extra[k], new_extra[k])


def _compare_aliases(
    old_aliases: list[Alias],
    new_aliases: list[Alias],
    path_prefix: str,
    report: DiffReport,
) -> None:
    if old_aliases == new_aliases:
        return
    old_map = {(a.context, a.name): a for a in old_aliases}
    new_map = {(a.context, a.name): a for a in new_aliases}
    for key in sorted(old_map.keys() - new_map.keys()):
        report.add("removed", f"{path_prefix}.aliases[{key[0]}:{key[1]}]", old_val=key[1])
    for key in sorted(new_map.keys() - old_map.keys()):
        report.add("added", f"{path_prefix}.aliases[{key[0]}:{key[1]}]", new_val=key[1])


def _compare_choices(
    old_choices_list: list[Choice],
    new_choices_list: list[Choice],
    path_prefix: str,
    report: DiffReport,
) -> None:
    old_choices = {c.choiceValue: c for c in old_choices_list}
    new_choices = {c.choiceValue: c for c in new_choices_list}

    for cv, old_c in old_choices.items():
        if cv not in new_choices:
            report.add(
                "removed",
                f"{path_prefix}.choices[{cv}]",
                old_val=old_c.choiceText,
            )

    for cv, new_c in new_choices.items():
        if cv not in old_choices:
            report.add(
                "added",
                f"{path_prefix}.choices[{cv}]",
                new_val=new_c.choiceText,
            )
        else:
            old_c = old_choices[cv]
            for attr in ("choiceText", "position", "rank"):
                ov = getattr(old_c, attr)
                nv = getattr(new_c, attr)
                if ov != nv:
                    report.add(
                        "modified",
                        f"{path_prefix}.choices[{cv}].{attr}",
                        ov,
                        nv,
                    )
            _compare_aliases(old_c.aliases, new_c.aliases, f"{path_prefix}.choices[{cv}]", report)
            _compare_extra_attributes(
                old_c.extraAttributes,
                new_c.extraAttributes,
                f"{path_prefix}.choices[{cv}]",
                report,
            )


def _compare_variables(
    old_vars_list: list[Variable],
    new_vars_list: list[Variable],
    path_prefix: str,
    report: DiffReport,
) -> None:
    old_vars = {v.variableName: v for v in old_vars_list}
    new_vars = {v.variableName: v for v in new_vars_list}

    for vn, old_v in old_vars.items():
        if vn not in new_vars:
            report.add("removed", f"{path_prefix}.variables[{vn}]", old_val=old_v.label or vn)

    for vn, new_v in new_vars.items():
        if vn not in old_vars:
            report.add("added", f"{path_prefix}.variables[{vn}]", new_val=new_v.label or vn)
        else:
            old_v = old_vars[vn]
            old_vt = normalize_variable_type(old_v.variableType, precision=old_v.precision)
            new_vt = normalize_variable_type(new_v.variableType, precision=new_v.precision)
            if old_vt != new_vt:
                report.add(
                    "modified",
                    f"{path_prefix}.variables[{vn}].variableType",
                    old_v.variableType,
                    new_v.variableType,
                )
            for attr in (
                "label",
                "required",
                "sequence",
                "format",
                "precision",
            ):
                ov = getattr(old_v, attr)
                nv = getattr(new_v, attr)
                if ov != nv:
                    report.add("modified", f"{path_prefix}.variables[{vn}].{attr}", ov, nv)
            if (
                old_v.codeListOid is not None
                and new_v.codeListOid is not None
                and old_v.codeListOid != new_v.codeListOid
            ):
                report.add(
                    "modified",
                    f"{path_prefix}.variables[{vn}].codeListOid",
                    old_v.codeListOid,
                    new_v.codeListOid,
                )
            _compare_aliases(old_v.aliases, new_v.aliases, f"{path_prefix}.variables[{vn}]", report)
            _compare_extra_attributes(
                old_v.extraAttributes,
                new_v.extraAttributes,
                f"{path_prefix}.variables[{vn}]",
                report,
            )
            _compare_choices(
                old_v.choices,
                new_v.choices,
                f"{path_prefix}.variables[{vn}]",
                report,
            )


def _has_rich_item_groups(form: Form) -> bool:
    if len(form.itemGroups) > 1:
        return True
    if len(form.itemGroups) == 1:
        ig = form.itemGroups[0]
        if ig.aliases or ig.origin or ig.role or ig.comment or ig.description:
            return True
    return False


def _compare_item_groups(
    old_groups: list[ItemGroup],
    new_groups: list[ItemGroup],
    path_prefix: str,
    report: DiffReport,
    *,
    compare_nested_variables: bool,
) -> None:
    old_by_oid = {ig.oid: ig for ig in old_groups}
    new_by_oid = {ig.oid: ig for ig in new_groups}

    for ig_oid, old_ig in old_by_oid.items():
        if ig_oid not in new_by_oid:
            report.add("removed", f"{path_prefix}[{ig_oid}]", old_val=old_ig.name or ig_oid)

    for ig_oid, new_ig in new_by_oid.items():
        if ig_oid not in old_by_oid:
            report.add("added", f"{path_prefix}[{ig_oid}]", new_val=new_ig.name or ig_oid)
        else:
            old_ig = old_by_oid[ig_oid]
            for attr in (
                "name",
                "repeating",
                "isReferenceData",
                "mandatory",
                "orderNumber",
                "sasDatasetName",
                "domain",
                "origin",
                "role",
                "purpose",
                "comment",
                "description",
                "collectionExceptionConditionOid",
            ):
                ov = getattr(old_ig, attr)
                nv = getattr(new_ig, attr)
                if ov != nv:
                    report.add("modified", f"{path_prefix}[{ig_oid}].{attr}", ov, nv)
            _compare_aliases(old_ig.aliases, new_ig.aliases, f"{path_prefix}[{ig_oid}]", report)
            _compare_extra_attributes(
                old_ig.extraAttributes,
                new_ig.extraAttributes,
                f"{path_prefix}[{ig_oid}]",
                report,
            )
            if compare_nested_variables:
                _compare_variables(
                    old_ig.variables,
                    new_ig.variables,
                    f"{path_prefix}[{ig_oid}]",
                    report,
                )
            else:
                old_vnames = [v.variableName for v in old_ig.variables]
                new_vnames = [v.variableName for v in new_ig.variables]
                if old_vnames != new_vnames:
                    report.add(
                        "modified",
                        f"{path_prefix}[{ig_oid}].variables",
                        old_vnames,
                        new_vnames,
                    )


def _referenced_codelist_oids(dd: DataDictionary) -> set[str]:
    refs: set[str] = set()
    for form in dd.forms:
        for var in form.variables:
            if var.codeListOid:
                refs.add(var.codeListOid)
            role_cl = var.extraAttributes.get("RoleCodeListOID") or var.extraAttributes.get(
                "roleCodeListOid"
            )
            if isinstance(role_cl, str) and role_cl.strip():
                refs.add(role_cl.strip())
    for ref_ig in dd.referenceItemGroups:
        for var in ref_ig.variables:
            if var.codeListOid:
                refs.add(var.codeListOid)
            role_cl = var.extraAttributes.get("RoleCodeListOID") or var.extraAttributes.get(
                "roleCodeListOid"
            )
            if isinstance(role_cl, str) and role_cl.strip():
                refs.add(role_cl.strip())
    return refs


def _has_rich_codelist(cl: CodeList, referenced_oids: set[str]) -> bool:
    return bool(
        cl.oid not in referenced_oids
        or cl.sasFormatName
        or cl.description
        or cl.externalCodeList
        or cl.aliases
        or cl.extraAttributes
    )


def _compare_codelists(
    old_cls: list[CodeList],
    new_cls: list[CodeList],
    report: DiffReport,
) -> None:
    old_by_oid = {cl.oid: cl for cl in old_cls}
    new_by_oid = {cl.oid: cl for cl in new_cls}
    for cl_oid, old_cl in old_by_oid.items():
        if cl_oid not in new_by_oid:
            report.add("removed", f"codeLists[{cl_oid}]", old_val=old_cl.name or cl_oid)
    for cl_oid, new_cl in new_by_oid.items():
        if cl_oid not in old_by_oid:
            report.add("added", f"codeLists[{cl_oid}]", new_val=new_cl.name or cl_oid)
        else:
            old_cl = old_by_oid[cl_oid]
            for attr in ("name", "dataType", "sasFormatName", "description", "externalCodeList"):
                ov = getattr(old_cl, attr)
                nv = getattr(new_cl, attr)
                if ov != nv:
                    report.add("modified", f"codeLists[{cl_oid}].{attr}", ov, nv)
            _compare_aliases(old_cl.aliases, new_cl.aliases, f"codeLists[{cl_oid}]", report)
            _compare_extra_attributes(
                old_cl.extraAttributes,
                new_cl.extraAttributes,
                f"codeLists[{cl_oid}]",
                report,
            )
            _compare_choices(old_cl.choices, new_cl.choices, f"codeLists[{cl_oid}]", report)


def _rule_key(r: BusinessLogicRule, occurrence_index: int = 0) -> str:
    if r.id is not None and str(r.id).strip() != "":
        return str(r.id)
    rtype = r.type or ""
    rform = r.form or ""
    rname = r.name or ""
    return f"{rtype}:{rform}:{rname}:{occurrence_index}"


def _index_rules(rules: list[BusinessLogicRule]) -> dict[str, BusinessLogicRule]:
    indexed: dict[str, BusinessLogicRule] = {}
    unnamed_counts: dict[tuple[str, str, str], int] = {}
    for r in rules:
        if r.id is not None and str(r.id).strip() != "":
            indexed[str(r.id)] = r
        else:
            sig = (r.type or "", r.form or "", r.name or "")
            occ_idx = unnamed_counts.get(sig, 0)
            unnamed_counts[sig] = occ_idx + 1
            indexed[_rule_key(r, occ_idx)] = r
    return indexed


def _compare_rules(
    old_rules: list[BusinessLogicRule],
    new_rules: list[BusinessLogicRule],
    path_prefix: str,
    report: DiffReport,
) -> None:
    old_by_id = _index_rules(old_rules)
    new_by_id = _index_rules(new_rules)

    for rid, old_r in old_by_id.items():
        if rid not in new_by_id:
            report.add("removed", f"{path_prefix}.rule[{rid}]", old_val=old_r.name or rid)

    for rid, new_r in new_by_id.items():
        if rid not in old_by_id:
            report.add("added", f"{path_prefix}.rule[{rid}]", new_val=new_r.name or rid)
        else:
            old_r = old_by_id[rid]
            for attr in ("name", "status", "type", "form", "sequence", "logic", "logicRawXml"):
                ov = getattr(old_r, attr)
                nv = getattr(new_r, attr)
                if ov != nv:
                    report.add("modified", f"{path_prefix}.rule[{rid}].{attr}", ov, nv)
            _compare_aliases(old_r.aliases, new_r.aliases, f"{path_prefix}.rule[{rid}]", report)
            _compare_extra_attributes(
                old_r.extraAttributes,
                new_r.extraAttributes,
                f"{path_prefix}.rule[{rid}]",
                report,
            )


def diff(old_dict: DataDictionary, new_dict: DataDictionary) -> DiffReport:
    """Compute structural differences between two DataDictionary instances.

    Args:
        old_dict: Baseline DataDictionary.
        new_dict: Updated DataDictionary.

    Returns:
        DiffReport summarizing additions, removals, and modifications.
    """
    report = DiffReport()

    # 1. Compare Metadata (ignoring generatedAt)
    for attr in ("schemaVersion", "studyKey", "source"):
        ov = getattr(old_dict.metadata, attr)
        nv = getattr(new_dict.metadata, attr)
        if ov != nv:
            report.add("modified", f"metadata.{attr}", ov, nv)
    _compare_aliases(old_dict.metadata.aliases, new_dict.metadata.aliases, "metadata", report)
    _compare_extra_attributes(
        old_dict.metadata.extraAttributes, new_dict.metadata.extraAttributes, "metadata", report
    )

    # 2. Compare Forms
    old_forms = {f.formKey: f for f in old_dict.forms}
    new_forms = {f.formKey: f for f in new_dict.forms}

    for fk, old_f in old_forms.items():
        if fk not in new_forms:
            report.add("removed", f"forms[{fk}]", old_val=old_f.formName or fk)

    for fk, new_f in new_forms.items():
        if fk not in old_forms:
            report.add("added", f"forms[{fk}]", new_val=new_f.formName or fk)
        else:
            old_f = old_forms[fk]
            if old_f.formName != new_f.formName:
                report.add("modified", f"forms[{fk}].formName", old_f.formName, new_f.formName)

            old_fid = normalize_form_id(old_f.formId, fk)
            new_fid = normalize_form_id(new_f.formId, fk)
            if old_fid is not None and new_fid is not None and old_fid != new_fid:
                report.add("modified", f"forms[{fk}].formId", old_f.formId, new_f.formId)

            old_ft = normalize_form_type(old_f.formType, default="Subject")
            new_ft = normalize_form_type(new_f.formType, default="Subject")
            if old_ft != new_ft:
                report.add("modified", f"forms[{fk}].formType", old_f.formType, new_f.formType)

            _compare_aliases(old_f.aliases, new_f.aliases, f"forms[{fk}]", report)
            _compare_extra_attributes(
                old_f.extraAttributes, new_f.extraAttributes, f"forms[{fk}]", report
            )

            # Compare Variables on form
            _compare_variables(old_f.variables, new_f.variables, f"forms[{fk}]", report)

            # Compare ItemGroups on form when present on both sides or multi-group / rich
            if (
                (old_f.itemGroups and new_f.itemGroups)
                or _has_rich_item_groups(old_f)
                or _has_rich_item_groups(new_f)
            ):
                _compare_item_groups(
                    old_f.itemGroups,
                    new_f.itemGroups,
                    f"forms[{fk}].itemGroups",
                    report,
                    compare_nested_variables=False,
                )

            # Compare Business Logic Rules on form
            _compare_rules(old_f.businessLogic, new_f.businessLogic, f"forms[{fk}]", report)

    # 3. Compare standalone ReferenceData ItemGroups
    if old_dict.referenceItemGroups or new_dict.referenceItemGroups:
        _compare_item_groups(
            old_dict.referenceItemGroups,
            new_dict.referenceItemGroups,
            "referenceItemGroups",
            report,
            compare_nested_variables=True,
        )

    # 4. Compare study-level CodeLists when present on both sides or standalone/rich
    old_ref_cls = _referenced_codelist_oids(old_dict)
    new_ref_cls = _referenced_codelist_oids(new_dict)
    if (
        (old_dict.codeLists and new_dict.codeLists)
        or any(_has_rich_codelist(cl, old_ref_cls) for cl in old_dict.codeLists)
        or any(_has_rich_codelist(cl, new_ref_cls) for cl in new_dict.codeLists)
    ):
        _compare_codelists(old_dict.codeLists, new_dict.codeLists, report)

    # 5. Compare Unassigned Business Logic Rules
    _compare_rules(
        old_dict.unassignedBusinessLogic,
        new_dict.unassignedBusinessLogic,
        "unassignedBusinessLogic",
        report,
    )

    return report
