"""Unit tests for precompiled form validation plans and logic rule compilation."""

from __future__ import annotations

import copy
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from unittest.mock import patch

from imednet.datadict.logic import LogicTreeEvaluator, extract_variable_constraints
from imednet.datadict.models import BusinessLogicRule, Choice, DataDictionary, Form
from imednet.datadict.models import Variable as DDVariable
from imednet.models.variables import Variable as APIVariable
from imednet.validation import cache as cache_mod
from imednet.validation.cache import (
    SchemaCache,
    calculate_readiness_score,
    validate_record_data,
    validate_record_entry,
    validate_records_batch,
)


def _build_api_schema_cache(num_vars: int = 40, study_key: str = "STUDY1") -> SchemaCache:
    cache = SchemaCache()
    variables = [
        APIVariable(
            study_key=study_key,
            form_key="F1",
            form_id=101,
            variable_name=f"v{i}",
            variable_type="integer" if i % 2 == 0 else "text",
        )
        for i in range(num_vars)
    ]
    cache.populate(variables, study_key=study_key)
    return cache


def _build_datadict(num_vars: int = 40, num_rules: int = 10) -> DataDictionary:
    variables: list[DDVariable] = []
    for i in range(num_vars):
        if i % 3 == 0:
            variables.append(
                DDVariable(
                    variableName=f"v{i}",
                    variableType="integer",
                    required="Yes" if i < 10 else "No",
                    extraAttributes={"minValue": 0, "maxValue": 1000},
                )
            )
        elif i % 3 == 1:
            variables.append(
                DDVariable(
                    variableName=f"v{i}",
                    variableType="radio",
                    required="No",
                    choices=[
                        Choice(choiceText="Option A", choiceValue="A"),
                        Choice(choiceText="Option B", choiceValue="B"),
                    ],
                )
            )
        else:
            variables.append(
                DDVariable(
                    variableName=f"v{i}",
                    variableType="text",
                    required="No",
                    extraAttributes={"maxLength": 50},
                )
            )

    rules = [
        BusinessLogicRule(
            id=f"R{r}",
            name=f"Rule {r}",
            type="Form",
            status="Active",
            form="F1",
            logic={
                "rule": {
                    "conditions": {
                        "and": [
                            {"variable": f"v{(r * 3) % num_vars}", "operator": ">", "value": "999"},
                            {
                                "variable": f"v{(r * 3 + 1) % num_vars}",
                                "operator": "==",
                                "value": "B",
                            },
                        ]
                    },
                    "actions": {"action": {"type": "error", "message": f"Rule {r} violated"}},
                }
            },
        )
        for r in range(num_rules)
    ]
    return DataDictionary(
        forms=[Form(formKey="F1", formId=101, variables=variables, businessLogic=rules)]
    )


def _build_records(
    num_records: int, num_vars: int, *, for_api: bool = False
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for rec_idx in range(num_records):
        data: dict[str, Any] = {}
        for i in range(num_vars):
            if for_api:
                data[f"v{i}"] = rec_idx if i % 2 == 0 else f"val_{rec_idx}"
            elif i % 3 == 0:
                data[f"v{i}"] = rec_idx % 100
            elif i % 3 == 1:
                data[f"v{i}"] = "A" if rec_idx % 2 == 0 else "B"
            else:
                data[f"v{i}"] = f"txt_{rec_idx}"
        records.append({"formKey": "F1", "recordData": data})
    return records


def test_batch_validation_extracts_constraints_once_per_variable_for_schema_cache() -> None:
    cache = _build_api_schema_cache(num_vars=40)
    records = _build_records(500, 40, for_api=True)

    with patch.object(
        cache_mod,
        "extract_variable_constraints",
        wraps=extract_variable_constraints,
    ) as spy:
        report = validate_records_batch(cache, records, study_key="STUDY1", collect_errors=True)

    assert report.is_valid
    assert report.valid_records == 500
    assert spy.call_count <= 40


def test_batch_validation_extracts_constraints_once_per_variable_for_datadict() -> None:
    dd = _build_datadict(num_vars=40, num_rules=10)
    records = _build_records(500, 40, for_api=False)

    with patch.object(
        cache_mod,
        "extract_variable_constraints",
        wraps=extract_variable_constraints,
    ) as spy:
        report = validate_records_batch(dd, records, collect_errors=True)

    assert report.is_valid
    assert report.valid_records == 500
    assert spy.call_count <= 40


def test_readiness_score_extracts_constraints_once_per_variable() -> None:
    cache = _build_api_schema_cache(num_vars=40)
    api_records = _build_records(500, 40, for_api=True)

    with patch.object(
        cache_mod,
        "extract_variable_constraints",
        wraps=extract_variable_constraints,
    ) as spy_cache:
        for rec in api_records:
            score, reasons = calculate_readiness_score(
                cache, "F1", rec["recordData"], study_key="STUDY1"
            )
            assert score == 100.0
            assert reasons == []
    assert spy_cache.call_count <= 40

    dd = _build_datadict(num_vars=40, num_rules=10)
    dd_records = _build_records(500, 40, for_api=False)

    with patch.object(
        cache_mod,
        "extract_variable_constraints",
        wraps=extract_variable_constraints,
    ) as spy_dd:
        for rec in dd_records:
            score, reasons = calculate_readiness_score(dd, "F1", rec["recordData"])
            assert score == 100.0
            assert reasons == []
    assert spy_dd.call_count <= 40


def test_datadict_rules_zero_unwrap_and_collect_after_compilation() -> None:
    dd = _build_datadict(num_vars=40, num_rules=10)
    records = _build_records(500, 40, for_api=False)

    # Initial compilation on first call
    with (
        patch.object(
            LogicTreeEvaluator,
            "_unwrap_root",
            wraps=LogicTreeEvaluator._unwrap_root,
        ) as unwrap_init,
        patch.object(
            LogicTreeEvaluator,
            "_collect_leaf_conditions",
            wraps=cache_mod._LOGIC_EVALUATOR._collect_leaf_conditions,
        ) as collect_init,
    ):
        validate_record_data(dd, "F1", records[0]["recordData"])
    assert unwrap_init.call_count == 10
    assert collect_init.call_count == 0

    # Subsequent 500 batch validations + 500 readiness calls perform zero AST unwrapping/collection
    with (
        patch.object(
            LogicTreeEvaluator,
            "_unwrap_root",
            wraps=LogicTreeEvaluator._unwrap_root,
        ) as unwrap_spy,
        patch.object(
            LogicTreeEvaluator,
            "_collect_leaf_conditions",
            wraps=cache_mod._LOGIC_EVALUATOR._collect_leaf_conditions,
        ) as collect_spy,
    ):
        report = validate_records_batch(dd, records, collect_errors=True)
        assert report.is_valid
        for rec in records:
            score, reasons = calculate_readiness_score(dd, "F1", rec["recordData"])
            assert score == 100.0
            assert reasons == []

    assert unwrap_spy.call_count == 0
    assert collect_spy.call_count == 0


def test_schema_cache_populate_invalidates_only_target_study_partition() -> None:
    cache = SchemaCache()
    v_s1 = APIVariable(
        study_key="S1",
        form_key="F1",
        form_id=1,
        variable_name="age",
        variable_type="integer",
    )
    v_s2 = APIVariable(
        study_key="S2",
        form_key="F1",
        form_id=2,
        variable_name="age",
        variable_type="integer",
    )
    cache.populate([v_s1], study_key="S1")
    cache.populate([v_s2], study_key="S2")

    # Warm compiled plans for both partitions
    assert validate_record_data(cache, "F1", {}, study_key="S1", collect_errors=True).is_valid
    assert validate_record_data(cache, "F1", {}, study_key="S2", collect_errors=True).is_valid
    s2_plan_before = cache._compiled_form_plans[("S2", "F1")]

    # Repopulate S1 with a required variable
    v_s1_req = APIVariable(
        study_key="S1",
        form_key="F1",
        form_id=1,
        variable_name="age",
        variable_type="integer",
    )
    v_s1_req.__dict__["required"] = "Yes"
    cache.populate([v_s1_req], study_key="S1")

    # S2 plan must remain intact and unaffected
    assert ("S2", "F1") in cache._compiled_form_plans
    assert cache._compiled_form_plans[("S2", "F1")] is s2_plan_before
    assert ("S1", "F1") not in cache._compiled_form_plans

    # S1 now enforces required; S2 still passes empty
    s1_report = validate_record_data(cache, "F1", {}, study_key="S1", collect_errors=True)
    assert not s1_report.is_valid
    assert any(err.rule_id == "required" for err in s1_report.errors)
    assert validate_record_data(cache, "F1", {}, study_key="S2", collect_errors=True).is_valid


def test_datadict_in_place_mutations_trigger_recompilation() -> None:
    var_choice = DDVariable(
        variableName="status",
        variableType="radio",
        required="No",
        choices=[Choice(choiceText="Active", choiceValue="A")],
    )
    var_num = DDVariable(
        variableName="score",
        variableType="integer",
        required="No",
        extraAttributes={"minValue": 0, "maxValue": 100},
    )
    var_code = DDVariable(variableName="code", variableType="text", required="No")
    rule = BusinessLogicRule(
        id="R1",
        name="Disallow BAD",
        type="Form",
        status="Active",
        form="F1",
        logic={
            "conditions": {"variable": "code", "operator": "==", "value": "BAD"},
            "actions": {"action": {"type": "error", "message": "Code cannot be BAD"}},
        },
    )
    dd = DataDictionary(
        forms=[Form(formKey="F1", variables=[var_choice, var_num, var_code], businessLogic=[rule])]
    )

    # Initial warm validation
    assert validate_record_data(dd, "F1", {"score": 75, "code": "OK"}, collect_errors=True).is_valid

    # 1. Mutate required
    var_choice.required = "Yes"
    rep_req = validate_record_data(dd, "F1", {"score": 75, "code": "OK"}, collect_errors=True)
    assert not rep_req.is_valid
    assert any(err.rule_id == "required" for err in rep_req.errors)

    # 2. Mutate choices
    assert not validate_record_data(
        dd, "F1", {"status": "B", "score": 75, "code": "OK"}, collect_errors=True
    ).is_valid
    var_choice.choices.append(Choice(choiceText="Beta", choiceValue="B"))
    assert validate_record_data(
        dd, "F1", {"status": "B", "score": 75, "code": "OK"}, collect_errors=True
    ).is_valid

    # 3. Mutate extraAttributes bounds
    var_num.extraAttributes["maxValue"] = 50
    rep_bound = validate_record_data(
        dd, "F1", {"status": "B", "score": 75, "code": "OK"}, collect_errors=True
    )
    assert not rep_bound.is_valid
    assert any(err.rule_id == "range_check" for err in rep_bound.errors)

    # 4. Mutate BusinessLogicRule.logic in place
    assert not validate_record_data(
        dd, "F1", {"status": "B", "score": 25, "code": "BAD"}, collect_errors=True
    ).is_valid
    assert rule.logic is not None
    rule.logic["conditions"]["value"] = "NEW_BAD"
    assert validate_record_data(
        dd, "F1", {"status": "B", "score": 25, "code": "BAD"}, collect_errors=True
    ).is_valid
    assert not validate_record_data(
        dd, "F1", {"status": "B", "score": 25, "code": "NEW_BAD"}, collect_errors=True
    ).is_valid


def test_datadict_serialization_equality_and_deepcopy_unchanged() -> None:
    dd1 = _build_datadict(num_vars=5, num_rules=2)
    dd2 = _build_datadict(num_vars=5, num_rules=2)
    records = _build_records(5, 5, for_api=False)

    # Populate private caches on dd1 only
    assert validate_records_batch(dd1, records, collect_errors=True).is_valid
    assert dd1.form_key_from_id(101) == "F1"

    assert dd1 == dd2
    assert dd1.model_dump() == dd2.model_dump()
    assert dd1.model_dump_json() == dd2.model_dump_json()

    dd_copy = copy.deepcopy(dd1)
    assert dd_copy == dd1
    assert validate_records_batch(dd_copy, records, collect_errors=True).is_valid


def test_compiled_dynamic_regex_preserves_safety_checks() -> None:
    dd = DataDictionary(
        forms=[
            Form(
                formKey="F1",
                variables=[
                    DDVariable(variableName="val", variableType="text"),
                    DDVariable(variableName="pat", variableType="text"),
                ],
                businessLogic=[
                    BusinessLogicRule(
                        id="R_DYN",
                        name="Dynamic Regex",
                        type="Form",
                        status="Active",
                        form="F1",
                        logic={
                            "conditions": {
                                "variable": "val",
                                "operator": "regex",
                                "compareVariable": "pat",
                            },
                            "actions": {"action": {"type": "error", "message": "Matched pattern"}},
                        },
                    )
                ],
            )
        ]
    )

    # Safe pattern triggers error when matched
    rep_match = validate_record_data(
        dd, "F1", {"val": "ERR-123", "pat": r"^ERR-\d+$"}, collect_errors=True
    )
    assert not rep_match.is_valid

    # Unsafe ReDoS pattern is safely skipped instead of executing backtracking regex
    rep_unsafe = validate_record_data(
        dd, "F1", {"val": "a" * 30 + "!", "pat": r"^(a+)+$"}, collect_errors=True
    )
    assert rep_unsafe.is_valid


def test_custom_validation_schema_protocol_fallback() -> None:
    class CustomVar:
        def __init__(self, name: str, vtype: str, required: str = "No") -> None:
            self.variable_name = name
            self.variable_type = vtype
            self.required = required

    class CustomSchema:
        enforces_required = True
        enforces_choices = True
        enforces_bounds = True
        enforces_rules = True

        def variables_for_form(self, form_key: str) -> dict[str, Any]:
            if form_key != "CUSTOM":
                return {}
            return {
                "age": CustomVar("age", "integer", required="Yes"),
                "note": CustomVar("note", "text", required="No"),
            }

        def form_key_from_id(self, form_id: int | str) -> str | None:
            return "CUSTOM" if str(form_id) == "77" else None

    schema = CustomSchema()
    assert validate_record_data(schema, "CUSTOM", {"age": 42}, collect_errors=True).is_valid
    assert not validate_record_data(schema, "CUSTOM", {}, collect_errors=True).is_valid
    assert validate_record_entry(
        schema, {"formId": 77, "recordData": {"age": 42}}, collect_errors=True
    ).is_valid
    batch_report = validate_records_batch(
        schema,
        [
            {"formKey": "CUSTOM", "recordData": {"age": 42}},
            {"formKey": "CUSTOM", "recordData": {"age": "not_an_int"}},
        ],
        collect_errors=True,
    )
    assert batch_report.valid_records == 1
    assert batch_report.invalid_records == 1

    score, reasons = calculate_readiness_score(schema, "CUSTOM", {"age": 42, "note": "ok"})
    assert score == 100.0
    assert reasons == []


def test_concurrent_reads_on_shared_schema_cache_and_datadict() -> None:
    cache = _build_api_schema_cache(num_vars=20)
    api_records = _build_records(50, 20, for_api=True)
    dd = _build_datadict(num_vars=20, num_rules=5)
    dd_records = _build_records(50, 20, for_api=False)

    def _run_cache_worker() -> bool:
        rep = validate_records_batch(cache, api_records, study_key="STUDY1", collect_errors=True)
        score, reasons = calculate_readiness_score(
            cache, "F1", api_records[0]["recordData"], study_key="STUDY1"
        )
        return rep.is_valid and rep.valid_records == 50 and score == 100.0 and reasons == []

    def _run_dd_worker() -> bool:
        rep = validate_records_batch(dd, dd_records, collect_errors=True)
        score, reasons = calculate_readiness_score(dd, "F1", dd_records[0]["recordData"])
        return rep.is_valid and rep.valid_records == 50 and score == 100.0 and reasons == []

    with ThreadPoolExecutor(max_workers=8) as pool:
        cache_futures = [pool.submit(_run_cache_worker) for _ in range(8)]
        dd_futures = [pool.submit(_run_dd_worker) for _ in range(8)]
        assert all(f.result() for f in cache_futures)
        assert all(f.result() for f in dd_futures)
