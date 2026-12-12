"""Unit tests for parse filters."""

import pytest

from imednet.cli import parse_filter_args, parse_record_data_filter
from imednet.models.visits import Visit


def test_parse_filter_args_none():
    """Test that parse filter args none."""
    assert parse_filter_args(None) is None


def test_parse_filter_args_types():
    """Test that parse filter args types."""
    result = parse_filter_args(["a=1", "b=true", "c=no", "d=text"])
    assert result == {"a": 1, "b": True, "c": "no", "d": "text"}


def test_parse_filter_args_comparison_operators():
    """Test that parse_filter_args preserves comparison operators without extra equals signs."""
    assert parse_filter_args(["dictionaryName==MedDRA"]) == {"dictionaryName": ("==", "MedDRA")}
    assert parse_filter_args(["revision>=2"]) == {"revision": (">=", 2)}
    assert parse_filter_args(["subjectStatus!=Enrolled"]) == {"subjectStatus": ("!=", "Enrolled")}
    assert parse_filter_args(["revision>1"]) == {"revision": (">", 1)}

    combined = parse_filter_args(
        [
            "dictionaryName==MedDRA",
            "revision>=2",
            "subjectStatus!=Enrolled",
            "count>1",
        ]
    )
    assert combined == {
        "dictionaryName": ("==", "MedDRA"),
        "revision": (">=", 2),
        "subjectStatus": ("!=", "Enrolled"),
        "count": (">", 1),
    }


def test_parse_filter_args_rejects_unknown_or_unallowlisted_visit_attribute(
    capfd: pytest.CaptureFixture[str],
):
    """Unknown or non-allowlisted filter keys for Visit fail deterministically and list valid attributes."""
    assert parse_filter_args(["interval_name=Screening"], model=Visit) == {
        "interval_name": "Screening"
    }
    assert parse_filter_args(["visit_id=1"], model=Visit) == {"visit_id": 1}
    assert parse_filter_args(["visitId==401"], model=Visit) == {"visitId": ("==", 401)}
    for bad_expr, expected_msg in (
        ("visit_key=SCREENING", "Unknown filter attribute 'visit_key' for Visit"),
        ("status=open", "Unknown filter attribute 'status' for Visit"),
    ):
        with pytest.raises(SystemExit) as exc_info:
            parse_filter_args([bad_expr], model=Visit)
        assert exc_info.value.code == 1
        captured = capfd.readouterr()
        assert expected_msg in captured.err
        assert "Valid attributes:" in captured.err
        assert "visitId" in captured.err


def test_parse_filter_args_invalid():
    """Test that parse filter args invalid."""
    with pytest.raises(SystemExit) as exc_info:
        parse_filter_args(["bad"])
    assert exc_info.value.code == 1


def test_parse_filter_args_invalid_escaped(capfd: pytest.CaptureFixture[str]):
    """Test that parse filter args invalid escaped."""
    with pytest.raises(SystemExit) as exc_info:
        parse_filter_args(["[red]bad[/red]"])
    assert exc_info.value.code == 1

    captured = capfd.readouterr()
    assert "[red]bad[/red]" in captured.err
    assert captured.out == ""


@pytest.mark.parametrize("op", ["<", "<=", ">", ">=", "==", "!="])
def test_parse_filter_args_table2_comparison_operators(op: str) -> None:
    """All six Table 2 comparison operators parse into (operator, value) tuples."""
    result = parse_filter_args([f"age{op}30"])
    assert result == {"age": (op, 30)}


def test_parse_filter_args_rejects_regex_operator(capfd: pytest.CaptureFixture[str]) -> None:
    """Standard --filter rejects =~ and lists allowed Table 2 operators."""
    with pytest.raises(SystemExit) as exc_info:
        parse_filter_args(["form_key=~DEMO"])
    assert exc_info.value.code == 1
    captured = capfd.readouterr()
    assert captured.out == ""
    assert "Allowed operators: ['!=', '<', '<=', '==', '>', '>=']" in captured.err
    assert "=~" not in captured.err.split("Allowed operators:")[-1]


def test_parse_filter_args_semicolon_and_repeatable() -> None:
    """Semicolon-joined and repeated --filter arguments combine as AND conditions."""
    result = parse_filter_args(["formId>10;formType==SUBJECT", "active=false"])
    assert result == {
        "formId": (">", 10),
        "formType": ("==", "SUBJECT"),
        "active": False,
    }


@pytest.mark.parametrize(
    "dup_args",
    [
        ["age>=18;age<=65"],
        ["record_id>=1", "recordId<=10"],
        ["recordId>=1;recordId<=10"],
    ],
)
def test_parse_filter_args_rejects_duplicate_and_attributes(
    dup_args: list[str], capfd: pytest.CaptureFixture[str]
) -> None:
    """Duplicate AND attributes (including mixed snake_case and camelCase) exit with code 1."""
    with pytest.raises(SystemExit) as exc_info:
        parse_filter_args(dup_args)
    assert exc_info.value.code == 1
    captured = capfd.readouterr()
    assert captured.out == ""
    assert "Duplicate filter attribute" in captured.err


def test_parse_filter_args_comma_or_connector() -> None:
    """Comma-separated OR filters build a validated server filter string."""
    result = parse_filter_args(["form_key==DM,form_key==VS"])
    assert result == {"filter": "formKey==DM,formKey==VS"}


def test_parse_filter_args_quoted_spaces_and_connectors() -> None:
    """Quoted values preserve spaces and connectors without triggering exclusivity errors."""
    result = parse_filter_args(['site_name=="Smith, John";status=="In Progress"'])
    assert result == {
        "site_name": ("==", "Smith, John"),
        "status": ("==", "In Progress"),
    }

    or_result = parse_filter_args(['siteName=="A;B",siteName=="C;D"'])
    assert or_result == {"filter": 'siteName=="A;B",siteName=="C;D"'}


@pytest.mark.parametrize(
    "bad_args",
    [
        ["a==1;b==2,c==3"],
        ["a==1,b==2", "c==3"],
        ["age > 10"],
        ['siteName=="Unclosed'],
        ["a===1"],
        ["a~=1"],
        ["=val"],
        ["key="],
        ["a==1;"],
        [""],
        ['key=="mid"quote"'],
        ['key==unquoted"quote'],
        ["123bad==1"],
    ],
)
def test_parse_filter_args_rejects_invalid_expressions_on_stderr(
    bad_args: list[str], capfd: pytest.CaptureFixture[str]
) -> None:
    """Invalid syntax or mixed ';' and ',' connectors exit 1 and write to stderr only."""
    with pytest.raises(SystemExit) as exc_info:
        parse_filter_args(bad_args)
    assert exc_info.value.code == 1
    captured = capfd.readouterr()
    assert captured.out == ""
    assert "Invalid filter" in captured.err


def test_parse_filter_args_preserves_zero_padded_keys_and_superscripts() -> None:
    """Zero-padded identifiers and Unicode superscripts stay strings without crashing."""
    from imednet.models.codings import Coding
    from imednet.models.subjects import Subject

    assert parse_filter_args(["subject_key=001"], model=Subject) == {"subject_key": "001"}
    assert parse_filter_args(["subject_key=123"], model=Subject) == {"subject_key": "123"}
    assert parse_filter_args(["code=0042", "value=²"], model=Coding) == {
        "code": "0042",
        "value": "²",
    }
    assert parse_filter_args(["subject_key=001", "value=²", "count=0", "page=12"]) == {
        "subject_key": "001",
        "value": "²",
        "count": 0,
        "page": 12,
    }


@pytest.mark.parametrize(
    ("expr", "expected_fragment"),
    [
        ("revision=abc", "Invalid integer value 'abc' for attribute 'revision'"),
        ("revision=²", "Invalid integer value '²' for attribute 'revision'"),
    ],
)
def test_parse_filter_args_rejects_invalid_model_integer_values(
    expr: str, expected_fragment: str, capfd: pytest.CaptureFixture[str]
) -> None:
    """Invalid integer values for model attributes exit 1 with diagnostic on stderr."""
    from imednet.models.codings import Coding

    with pytest.raises(SystemExit) as exc_info:
        parse_filter_args([expr], model=Coding)
    assert exc_info.value.code == 1
    captured = capfd.readouterr()
    assert captured.out == ""
    assert expected_fragment in captured.err


def test_parse_filter_args_rejects_invalid_model_boolean_values(
    capfd: pytest.CaptureFixture[str],
) -> None:
    """Invalid boolean values for model attributes exit 1 with diagnostic on stderr."""
    from imednet.models.forms import Form

    with pytest.raises(SystemExit) as exc_info:
        parse_filter_args(["disabled=maybe"], model=Form)
    assert exc_info.value.code == 1
    captured = capfd.readouterr()
    assert captured.out == ""
    assert "Invalid boolean value 'maybe' for attribute 'disabled'" in captured.err


def test_parse_filter_args_disallow_study_key(capfd: pytest.CaptureFixture[str]) -> None:
    """disallow_study_key=True rejects study_key and studyKey across single, AND, and OR filters."""
    from imednet.models.records import Record
    from imednet.models.studies import Study

    assert parse_filter_args(["study_key=S1"], model=Study, disallow_study_key=False) == {
        "study_key": "S1"
    }
    assert parse_filter_args(["studyKey==S1"], model=Study) == {"studyKey": ("==", "S1")}

    for exprs in (
        ["study_key=S1"],
        ["studyKey=S1"],
        ["form_key=DM;study_key=S1"],
        ["form_key=DM", "studyKey==S1"],
        ["study_key==S1,form_key==DM"],
        ["studyKey==S1,formKey==DM"],
    ):
        with pytest.raises(SystemExit) as exc_info:
            parse_filter_args(exprs, model=Record, disallow_study_key=True)
        assert exc_info.value.code == 1
        captured = capfd.readouterr()
        assert captured.out == ""
        assert "'study_key' and 'studyKey' cannot be used in --filter" in captured.err


def test_parse_record_data_filter_valid_and_none() -> None:
    """parse_record_data_filter accepts valid expressions, single '=' shorthand, sequences, regex =~, and literal none."""
    from imednet.utils.filters import validate_record_filter

    assert parse_record_data_filter(None) is None
    assert parse_record_data_filter([]) is None
    assert parse_record_data_filter("none") == "none"
    assert parse_record_data_filter("NONE") == "NONE"
    assert parse_record_data_filter("  none  ") == "none"
    assert parse_record_data_filter(["none"]) == "none"
    assert parse_record_data_filter("AESER=Serious") == "AESER==Serious"
    assert parse_record_data_filter("AESER=Serious;AGE>=18") == "AESER==Serious;AGE>=18"
    assert parse_record_data_filter(["AESER=Serious", "AGE>=18"]) == "AESER==Serious;AGE>=18"
    assert parse_record_data_filter('AETERM="A=B;C=D"') == 'AETERM=="A=B;C=D"'
    assert parse_record_data_filter('AETERM=="A=B"') == 'AETERM=="A=B"'
    assert parse_record_data_filter('AETERM=~"^Headache"') == 'AETERM=~"^Headache"'
    assert parse_record_data_filter("AETERM=~^a=b$") == "AETERM=~^a=b$"
    assert (
        parse_record_data_filter('AETERM=="Smith; John",AESER=Serious')
        == 'AETERM=="Smith; John",AESER==Serious'
    )
    # SDK validate_record_filter remains strict for single '='
    with pytest.raises(ValueError, match="Invalid filter operator '='"):
        validate_record_filter("AESER=Serious")


@pytest.mark.parametrize(
    ("bad_expr", "expected_fragment"),
    [
        ("", "cannot be empty"),
        ("   ", "cannot be empty"),
        (["AESER==Serious", ""], "cannot be empty"),
        (["AESER==Serious", "   "], "cannot be empty"),
        (["none", "AGE>=18"], "cannot combine 'none'"),
        (["AGE>=18", "NONE"], "cannot combine 'none'"),
        ("badfilter", "missing comparison operator"),
        ("AGE >= 18", "contains whitespace"),
        ("AESER==Serious;AGE>=18,SEX==F", "cannot combine both ';' (AND) and ',' (OR)"),
        (["AESER==Serious,SEX==F", "AGE>=18"], "cannot combine both ';' (AND) and ',' (OR)"),
        ('AETERM=="Unclosed', "unclosed quotation marks"),
        ("AGE>=18;AGE<=65", "Duplicate filter attribute 'AGE'"),
        (["AGE>=18", "AGE<=65"], "Duplicate filter attribute 'AGE'"),
    ],
)
def test_parse_record_data_filter_invalid(
    bad_expr: str | list[str],
    expected_fragment: str,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """Invalid recordDataFilter inputs exit with code 1 and write diagnostic to stderr."""
    with pytest.raises(SystemExit) as exc_info:
        parse_record_data_filter(bad_expr)
    assert exc_info.value.code == 1
    captured = capfd.readouterr()
    assert captured.out == ""
    assert "Invalid record data filter" in captured.err
    assert expected_fragment in captured.err
