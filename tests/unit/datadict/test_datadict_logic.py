"""Tests for business logic XML parsing."""

from __future__ import annotations

import pytest

from imednet.datadict.logic import parse_logic_xml


def test_parse_logic_xml_none_or_empty() -> None:
    """Test parsing empty or None inputs."""
    assert parse_logic_xml(None) is None
    assert parse_logic_xml("") is None
    assert parse_logic_xml("   ") is None


def test_parse_logic_xml_malformed() -> None:
    """Test handling of invalid XML syntax."""
    with pytest.raises(ValueError, match="Malformed business logic XML"):
        parse_logic_xml("<rule><unclosed></rule>")


def test_parse_logic_xml_recursive_entity_expansion() -> None:
    """Test that recursive entity expansion payloads fail safely with ValueError."""
    xml_str = """<?xml version="1.0"?>
    <!DOCTYPE lolz [
     <!ENTITY lol "lol">
     <!ELEMENT lolz (#PCDATA)>
     <!ENTITY lol1 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">
     <!ENTITY lol2 "&lol1;&lol1;&lol1;&lol1;&lol1;&lol1;&lol1;&lol1;&lol1;&lol1;">
    ]>
    <rule>&lol2;</rule>
    """
    with pytest.raises(ValueError, match="Malformed business logic XML"):
        parse_logic_xml(xml_str)


def test_parse_logic_xml_external_entity_declaration() -> None:
    """Test that external entity declarations fail safely with ValueError."""
    xml_str = """<?xml version="1.0"?>
    <!DOCTYPE data [
      <!ENTITY ext SYSTEM "http://127.0.0.1/evil.xml">
    ]>
    <rule>&ext;</rule>
    """
    with pytest.raises(ValueError, match="Malformed business logic XML"):
        parse_logic_xml(xml_str)


def test_parse_logic_xml_empty_elements_as_true() -> None:
    """Test that empty XML elements (<true/>, <new_record/>, <last/>) become True."""
    xml_str = """
    <rule>
        <systemGenerated>false</systemGenerated>
        <conditions>
            <condition>
                <variable>AE_SEV</variable>
                <operator>&gt;=</operator>
                <value>3</value>
                <true/>
            </condition>
        </conditions>
        <actions>
            <action>
                <type>query</type>
                <message>Severe event</message>
                <new_record/>
                <last/>
            </action>
        </actions>
    </rule>
    """
    result = parse_logic_xml(xml_str)
    assert result is not None
    assert result["systemGenerated"] == "false"

    condition = result["conditions"]["condition"]
    assert condition["variable"] == "AE_SEV"
    assert condition["operator"] == ">="
    assert condition["value"] == "3"
    assert condition["true"] is True

    action = result["actions"]["action"]
    assert action["type"] == "query"
    assert action["message"] == "Severe event"
    assert action["newRecord"] is True
    assert action["last"] is True


def test_parse_logic_xml_sibling_arrays() -> None:
    """Test that repeated sibling XML tags collapse into arrays."""
    xml_str = """
    <rule>
        <conditions>
            <condition>
                <variable>VAR1</variable>
            </condition>
            <condition>
                <variable>VAR2</variable>
            </condition>
        </conditions>
        <actions>
            <action>
                <type>query</type>
            </action>
            <action>
                <type>email</type>
            </action>
            <action>
                <type>lock</type>
            </action>
        </actions>
    </rule>
    """
    result = parse_logic_xml(xml_str)
    assert result is not None
    conditions = result["conditions"]["condition"]
    assert isinstance(conditions, list)
    assert len(conditions) == 2
    assert conditions[0]["variable"] == "VAR1"
    assert conditions[1]["variable"] == "VAR2"

    actions = result["actions"]["action"]
    assert isinstance(actions, list)
    assert len(actions) == 3
    assert actions[0]["type"] == "query"
    assert actions[1]["type"] == "email"
    assert actions[2]["type"] == "lock"


def test_parse_logic_xml_non_rule_root_tag_preserved() -> None:
    """Test that non-generic root tags (e.g. editCheck, calculation) are preserved in AST."""
    xml_str = "<editCheck><message>Value out of range</message></editCheck>"
    result = parse_logic_xml(xml_str)
    assert result is not None
    assert "editCheck" in result
    assert result["editCheck"]["message"] == "Value out of range"


def test_extract_variable_constraints_and_normalize_bounds_temporal_and_severity() -> None:
    """extract_variable_constraints and normalize_variable_bounds parse temporal bounds (ISO, MDY, DMY) and preserve Hard vs Soft severity."""
    from imednet.datadict.logic import extract_variable_constraints
    from imednet.datadict.models import Form, Variable
    from imednet.datadict.normalize import normalize_variable_bounds

    # 1. Hard vs Soft bounds via normalize_variable_bounds
    soft_bounds = normalize_variable_bounds({"softMin": "01-15-2026", "softMax": "12-31-2026"})
    assert soft_bounds == [
        {"comparator": "GE", "softHard": "Soft", "checkValue": "01-15-2026"},
        {"comparator": "LE", "softHard": "Soft", "checkValue": "12-31-2026"},
    ]

    hard_bounds = normalize_variable_bounds({"hardMin": "05-03-2026", "hardMax": "25-11-2026"})
    assert hard_bounds == [
        {"comparator": "GE", "softHard": "Hard", "checkValue": "05-03-2026"},
        {"comparator": "LE", "softHard": "Hard", "checkValue": "25-11-2026"},
    ]

    override_bounds = normalize_variable_bounds(
        {
            "lowerBound": "15-04-2026 08:30",
            "upperBound": "15-04-2026 18:45",
            "minBoundSeverity": "Soft",
            "maxBoundSeverity": "Hard",
        }
    )
    assert override_bounds == [
        {"comparator": "GE", "softHard": "Soft", "checkValue": "15-04-2026 08:30"},
        {"comparator": "LE", "softHard": "Hard", "checkValue": "15-04-2026 18:45"},
    ]

    # 2. extract_variable_constraints extracts temporal bounds (ISO, MDY, DMY) and Soft vs Hard severity
    form = Form(
        formKey="ENROLL",
        variables=[
            Variable(
                variableName="ENROLL_DT",
                variableType="Date",
                extraAttributes={
                    "hardMax": "2026-12-31",
                    "rangeChecks": [
                        {"comparator": "GE", "softHard": "Soft", "checkValue": "2026-01-01"}
                    ],
                },
            ),
            Variable(
                variableName="VISIT_DMY",
                variableType="Date DMY",
                extraAttributes={"softMin": "05-03-2026", "hardMax": "25-11-2026"},
            ),
            Variable(
                variableName="DOSE_DTM_DMY",
                variableType="DateTime DMY",
                extraAttributes={
                    "lowerBound": "15-04-2026 08:30",
                    "upperBound": "15-04-2026 18:45",
                    "softHard": "Soft",
                },
            ),
        ],
    )
    constraints = {var.variableName: extract_variable_constraints(var) for var in form.variables}
    enroll_c = constraints["ENROLL_DT"]
    assert enroll_c.min_temporal == "2026-01-01"
    assert enroll_c.max_temporal == "2026-12-31"
    assert enroll_c.min_severity == "Soft"
    assert enroll_c.max_severity == "Hard"

    dmy_c = constraints["VISIT_DMY"]
    assert dmy_c.min_temporal == "05-03-2026"
    assert dmy_c.max_temporal == "25-11-2026"
    assert dmy_c.min_severity == "Soft"
    assert dmy_c.max_severity == "Hard"

    dtm_c = constraints["DOSE_DTM_DMY"]
    assert dtm_c.min_temporal == "15-04-2026 08:30"
    assert dtm_c.max_temporal == "15-04-2026 18:45"
    assert dtm_c.min_severity == "Soft"
    assert dtm_c.max_severity == "Soft"


def test_extract_variable_constraints_unified_range_checks_overrides_and_dual_bounds() -> None:
    """extract_variable_constraints unifies explicit bounds, per-bound overrides, dual bounds, and ODM rangeChecks."""
    from types import SimpleNamespace

    from imednet.datadict.logic import RangeCheckConstraint, extract_variable_constraints
    from imednet.datadict.models import Variable

    # 1. Per-bound severity overrides take precedence over boundSeverity, softHard, and @HARD
    override_var = Variable(
        variableName="TEMP_C",
        variableType="Float",
        extraAttributes={
            "minValue": "35.0",
            "maxValue": "42.0",
            "minBoundSeverity": "Soft",
            "maxBoundSeverity": "Hard",
            "boundSeverity": "Hard",
            "softHard": "Hard",
            "fieldAnnotation": "@HARD",
        },
    )
    override_c = extract_variable_constraints(override_var)
    assert override_c.min_value == 35.0
    assert override_c.max_value == 42.0
    assert override_c.min_severity == "Soft"
    assert override_c.max_severity == "Hard"
    assert override_c.range_checks == (
        RangeCheckConstraint(comparator="GE", check_values=("35.0",), soft_hard="Soft"),
        RangeCheckConstraint(comparator="LE", check_values=("42.0",), soft_hard="Hard"),
    )

    # 2. Dual hard and soft bounds on one variable are both retained in range_checks
    dual_var = Variable(
        variableName="SBP",
        variableType="Integer",
        extraAttributes={
            "hardMin": "20",
            "softMin": "40",
            "softMax": "180",
            "hardMax": "260",
        },
    )
    dual_c = extract_variable_constraints(dual_var)
    assert dual_c.min_value == 20.0
    assert dual_c.max_value == 260.0
    assert dual_c.min_severity == "Hard"
    assert dual_c.max_severity == "Hard"
    assert dual_c.range_checks == (
        RangeCheckConstraint(comparator="GE", check_values=("20",), soft_hard="Hard"),
        RangeCheckConstraint(comparator="GE", check_values=("40",), soft_hard="Soft"),
        RangeCheckConstraint(comparator="LE", check_values=("260",), soft_hard="Hard"),
        RangeCheckConstraint(comparator="LE", check_values=("180",), soft_hard="Soft"),
    )

    # 3. Merging explicit hardMax with ODM rangeChecks preserves both and deduplicates identical entries
    merged_var = Variable(
        variableName="LAB_VAL",
        variableType="Float",
        extraAttributes={
            "hardMax": "100",
            "rangeChecks": [
                {
                    "comparator": "GE",
                    "softHard": "Soft",
                    "checkValue": "10",
                    "errorMessage": "Low lab value",
                },
                {
                    "comparator": "LE",
                    "softHard": "Hard",
                    "checkValue": "100",
                    "errorMessage": "Must be <= 100",
                },
            ],
        },
    )
    merged_c = extract_variable_constraints(merged_var)
    assert merged_c.range_checks == (
        RangeCheckConstraint(
            comparator="GE",
            check_values=("10",),
            soft_hard="Soft",
            error_message="Low lab value",
        ),
        RangeCheckConstraint(
            comparator="LE",
            check_values=("100",),
            soft_hard="Hard",
            error_message="Must be <= 100",
        ),
    )

    # 4. Direct attributes on a non-Variable object are read alongside extraAttributes
    direct_var = SimpleNamespace(
        variableName="DIRECT_DMY",
        variableType="Date DMY",
        hardMin="01-01-2026",
        softMin="15-01-2026",
        maxValue="31-12-2026",
        maxBoundSeverity="Soft",
        extraAttributes={},
    )
    direct_c = extract_variable_constraints(direct_var)
    assert direct_c.min_temporal == "01-01-2026"
    assert direct_c.max_temporal == "31-12-2026"
    assert direct_c.min_severity == "Hard"
    assert direct_c.max_severity == "Soft"
    assert direct_c.range_checks == (
        RangeCheckConstraint(comparator="GE", check_values=("01-01-2026",), soft_hard="Hard"),
        RangeCheckConstraint(comparator="GE", check_values=("15-01-2026",), soft_hard="Soft"),
        RangeCheckConstraint(comparator="LE", check_values=("31-12-2026",), soft_hard="Soft"),
    )
