"""Tests for datadict CLI subcommands."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from imednet.cli import app

FIXTURES_DIR = Path(__file__).parent.parent.parent / "fixtures" / "data_dictionary"


def test_cli_datadict_help(capsys: pytest.CaptureFixture[str]) -> None:
    """Test datadict CLI help message."""
    with pytest.raises(SystemExit) as exc:
        app(["datadict", "--help"])
    assert exc.value.code == 0
    captured = capsys.readouterr()
    assert "from-csv" in captured.out
    assert "from-odm" in captured.out
    assert "to-odm" in captured.out
    assert "from-redcap" in captured.out
    assert "from-api" in captured.out
    assert "validate" in captured.out
    assert "diff" in captured.out
    assert "schema" in captured.out


def test_cli_from_csv(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Test compiling JSON from CSV via CLI."""
    out_file = tmp_path / "compiled.json"
    app(["datadict", "from-csv", str(FIXTURES_DIR), "-o", str(out_file)])

    assert out_file.exists()
    content = json.loads(out_file.read_text(encoding="utf-8"))
    assert len(content["forms"]) == 3


def test_cli_schema_and_validate(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Test exporting schema and validating file via CLI."""
    # 1. Export schema
    schema_file = tmp_path / "schema.json"
    app(["datadict", "schema", "-o", str(schema_file)])
    assert schema_file.exists()

    # 2. Compile valid file
    out_file = tmp_path / "datadict.json"
    app(["datadict", "from-csv", str(FIXTURES_DIR), "-o", str(out_file)])

    # 3. Validate
    app(["datadict", "validate", str(out_file), "--schema", str(schema_file)])
    captured = capsys.readouterr()
    assert "Validation passed" in captured.out


def test_cli_validate_missing_file(capsys: pytest.CaptureFixture[str]) -> None:
    """Test datadict validate with nonexistent file produces FileNotFoundError."""
    with pytest.raises(SystemExit) as exc:
        app(["datadict", "validate", "nonexistent.json"])
    assert exc.value.code == 1
    captured = capsys.readouterr()
    assert "FileNotFoundError: Target file 'nonexistent.json' does not exist" in captured.err


def test_cli_diff(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Test structural diff command in CLI."""
    file1 = tmp_path / "dd1.json"
    file2 = tmp_path / "dd2.json"

    d1 = {
        "metadata": {"schemaVersion": "1.0.0"},
        "forms": [{"formKey": "DM", "formName": "Demographics", "variables": []}],
        "unassignedBusinessLogic": [],
    }
    d2 = {
        "metadata": {"schemaVersion": "1.0.0"},
        "forms": [{"formKey": "DM", "formName": "Demographics Renamed", "variables": []}],
        "unassignedBusinessLogic": [],
    }

    file1.write_text(json.dumps(d1), encoding="utf-8")
    file2.write_text(json.dumps(d2), encoding="utf-8")

    app(["datadict", "diff", str(file1), str(file2), "--format", "json"])
    captured = capsys.readouterr()
    parsed = json.loads(captured.out)
    assert parsed["has_changes"] is True


def test_cli_from_api(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Test from-api command with mocked SDK."""
    mock_sdk = Mock()
    mock_sdk.forms.list.return_value = [{"form_key": "AE", "form_name": "Adverse Events"}]
    mock_sdk.variables.list.return_value = [{"form_key": "AE", "variable_name": "AESTDAT"}]

    out_file = tmp_path / "api_out.json"
    with patch("imednet.cli.datadict.get_sdk", return_value=mock_sdk):
        app(["datadict", "from-api", "--study-key", "STUDY1", "-o", str(out_file)])

    assert out_file.exists()
    content = json.loads(out_file.read_text(encoding="utf-8"))
    assert content["metadata"]["studyKey"] == "STUDY1"
    assert content["forms"][0]["formKey"] == "AE"
    mock_sdk.close.assert_called_once()


def test_cli_from_api_closes_sdk_on_error(capsys: pytest.CaptureFixture[str]) -> None:
    """from-api closes the SDK HTTP transport even when load_from_api raises."""
    import httpx

    from imednet.sdk import ImednetSDK

    sdk = ImednetSDK(
        api_key="test_key",  # pragma: allowlist secret
        security_key="test_sec",  # pragma: allowlist secret
        transport=httpx.MockTransport(lambda _req: httpx.Response(500)),
    )
    assert not sdk._client._client.is_closed

    with (
        patch("imednet.cli.datadict.get_sdk", return_value=sdk),
        patch("imednet.cli.datadict.load_from_api", side_effect=RuntimeError("api boom")),
        pytest.raises(SystemExit) as exc_info,
    ):
        app(["datadict", "from-api", "--study-key", "STUDY1"])

    assert exc_info.value.code == 1
    assert sdk._client._client.is_closed
    assert "api boom" in capsys.readouterr().err


def test_cli_from_odm(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Test compiling JSON from CDISC ODM XML via CLI."""
    xml_content = """<?xml version="1.0" encoding="UTF-8"?>
<ODM xmlns="http://www.cdisc.org/ns/odm/v1.3">
  <Study OID="CLI_STUDY_ODM">
    <MetaDataVersion OID="MDV1">
      <FormDef OID="F1" Name="Form One">
        <ItemGroupRef ItemGroupOID="IG1" OrderNumber="1"/>
      </FormDef>
      <ItemGroupDef OID="IG1" Name="Group One">
        <ItemRef ItemOID="ITEM1" OrderNumber="1" Mandatory="Yes"/>
      </ItemGroupDef>
      <ItemDef OID="ITEM1" Name="ITEM1" DataType="text">
        <Question><TranslatedText>Question 1</TranslatedText></Question>
      </ItemDef>
    </MetaDataVersion>
  </Study>
</ODM>
"""
    xml_file = tmp_path / "odm.xml"
    xml_file.write_text(xml_content, encoding="utf-8")

    # 1. Output to file
    out_file = tmp_path / "from_odm.json"
    app(["datadict", "from-odm", str(xml_file), "-o", str(out_file)])
    assert out_file.exists()
    data = json.loads(out_file.read_text(encoding="utf-8"))
    assert data["metadata"]["studyKey"] == "CLI_STUDY_ODM"
    assert data["forms"][0]["formKey"] == "F1"
    assert data["forms"][0]["variables"][0]["variableName"] == "ITEM1"
    capsys.readouterr()

    # 2. Output to stdout
    app(["datadict", "from-odm", str(xml_file)])
    captured = capsys.readouterr()
    stdout_data = json.loads(captured.out)
    assert stdout_data["metadata"]["studyKey"] == "CLI_STUDY_ODM"

    # 3. Validate via CLI validate command
    app(["datadict", "validate", str(out_file)])
    captured = capsys.readouterr()
    assert "Validation passed" in captured.out


def test_cli_from_redcap(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Test compiling JSON from REDCap CSV via CLI."""
    csv_content = """"Variable / Field Name","Form Name","Field Type","Field Label","Choices, Calculations, OR Slider Labels"
"subj_id","demographics","text","Subject ID",
"gender","demographics","radio","Gender","1, Male | 2, Female"
"""
    csv_file = tmp_path / "redcap.csv"
    csv_file.write_text(csv_content, encoding="utf-8")

    # 1. Output to file with study key override
    out_file = tmp_path / "from_redcap.json"
    app(
        [
            "datadict",
            "from-redcap",
            str(csv_file),
            "--study-key",
            "CLI_REDCAP_STUDY",
            "-o",
            str(out_file),
        ]
    )
    assert out_file.exists()
    data = json.loads(out_file.read_text(encoding="utf-8"))
    assert data["metadata"]["studyKey"] == "CLI_REDCAP_STUDY"
    assert data["forms"][0]["formKey"] == "demographics"
    assert len(data["forms"][0]["variables"]) == 2
    capsys.readouterr()

    # 2. Output to stdout
    app(["datadict", "from-redcap", str(csv_file)])
    captured = capsys.readouterr()
    stdout_data = json.loads(captured.out)
    assert stdout_data["forms"][0]["formKey"] == "demographics"

    # 3. Validate via CLI validate command
    app(["datadict", "validate", str(out_file)])
    captured = capsys.readouterr()
    assert "Validation passed" in captured.out


def test_cli_to_odm(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Test exporting JSON data dictionary to CDISC ODM XML via CLI."""
    dd_data = {
        "metadata": {
            "schemaVersion": "1.0.0",
            "studyKey": "CLI_ODM_EXPORT_01",
        },
        "forms": [
            {
                "formKey": "DM",
                "formName": "Demographics",
                "variables": [
                    {
                        "variableName": "AGE",
                        "label": "Subject Age",
                        "variableType": "Integer",
                    }
                ],
            }
        ],
    }
    json_path = tmp_path / "study.json"
    json_path.write_text(json.dumps(dd_data), encoding="utf-8")

    # 1. Output to file
    xml_out = tmp_path / "exported.xml"
    app(["datadict", "to-odm", str(json_path), "-o", str(xml_out)])
    assert xml_out.exists()
    content = xml_out.read_text(encoding="utf-8")
    assert "<ODM" in content
    assert '<Study OID="CLI_ODM_EXPORT_01">' in content
    assert '<FormDef OID="DM"' in content
    capsys.readouterr()

    # 2. Output to stdout
    app(["datadict", "to-odm", str(json_path)])
    captured = capsys.readouterr()
    assert "<ODM" in captured.out
    assert '<Study OID="CLI_ODM_EXPORT_01">' in captured.out


def test_cli_from_odm_missing_file(capsys: pytest.CaptureFixture[str]) -> None:
    """Test datadict from-odm with nonexistent file produces FileNotFoundError and exits with 1."""
    with pytest.raises(SystemExit) as exc:
        app(["datadict", "from-odm", "nonexistent.xml"])
    assert exc.value.code == 1
    captured = capsys.readouterr()
    assert "Error loading from CDISC ODM:" in captured.err
    assert "Target file 'nonexistent.xml' does not exist" in captured.err


def test_cli_from_redcap_missing_file(capsys: pytest.CaptureFixture[str]) -> None:
    """Test datadict from-redcap with nonexistent file produces FileNotFoundError and exits with 1."""
    with pytest.raises(SystemExit) as exc:
        app(["datadict", "from-redcap", "nonexistent.csv"])
    assert exc.value.code == 1
    captured = capsys.readouterr()
    assert "Error loading from REDCap:" in captured.err
    assert "Target file 'nonexistent.csv' does not exist" in captured.err


def test_cli_odm_round_trip_divergent_variables_and_auto_query(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """CLI to-odm and from-odm --strict preserve divergent Variables and Auto Query with zero diffs."""
    dd_data = {
        "metadata": {
            "schemaVersion": "1.0.0",
            "studyKey": "CLI_DIVERGENT_ODM",
            "source": "cdisc_odm",
            "extraAttributes": {
                "studyName": "CLI_DIVERGENT_ODM",
                "protocolName": "CLI_DIVERGENT_ODM",
            },
        },
        "forms": [
            {
                "formKey": "DM",
                "formName": "Demographics",
                "formType": "Subject",
                "variables": [
                    {
                        "variableName": "VISDAT",
                        "label": "Demographics Visit Date",
                        "variableType": "Date",
                        "sequence": 1,
                        "required": "Auto Query",
                        "format": "YYYY-MM-DD",
                    },
                    {
                        "variableName": "SEX",
                        "label": "Sex",
                        "variableType": "Radio",
                        "sequence": 2,
                        "required": "Yes",
                        "choices": [
                            {"choiceValue": "M", "choiceText": "Male", "position": 1},
                            {"choiceValue": "F", "choiceText": "Female", "position": 2},
                        ],
                    },
                ],
            },
            {
                "formKey": "SV",
                "formName": "Subject Visit",
                "formType": "Subject",
                "variables": [
                    {
                        "variableName": "VISDAT",
                        "label": "Follow-up Visit Date",
                        "variableType": "Date",
                        "sequence": 1,
                        "required": "Yes",
                        "format": "10",
                    },
                    {
                        "variableName": "SEX",
                        "label": "Sex",
                        "variableType": "Radio",
                        "sequence": 2,
                        "required": "No",
                        "choices": [
                            {"choiceValue": "M", "choiceText": "Male", "position": 1},
                            {"choiceValue": "F", "choiceText": "Female", "position": 2},
                        ],
                    },
                ],
            },
        ],
    }
    src_json = tmp_path / "src.json"
    odm_xml = tmp_path / "exported.xml"
    reloaded_json = tmp_path / "reloaded.json"
    src_json.write_text(json.dumps(dd_data), encoding="utf-8")

    app(["datadict", "to-odm", str(src_json), "-o", str(odm_xml)])
    xml_text = odm_xml.read_text(encoding="utf-8")
    assert 'OID="IT.DM.VISDAT"' in xml_text
    assert 'OID="IT.SV.VISDAT"' in xml_text
    assert 'OID="SEX"' in xml_text
    assert 'OID="CL_SEX"' in xml_text
    assert 'imednet:RequiredPolicy="Auto Query"' in xml_text
    capsys.readouterr()

    app(["datadict", "from-odm", str(odm_xml), "--strict", "-o", str(reloaded_json)])
    capsys.readouterr()

    app(["datadict", "diff", str(src_json), str(reloaded_json), "--format", "json"])
    captured = capsys.readouterr()
    diff_payload = json.loads(captured.out)
    assert diff_payload["has_changes"] is False
    assert diff_payload["total_changes"] == 0


def test_cli_datadict_redacts_credentials_across_stderr_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """datadict subcommands redact IMEDNET_API_KEY, IMEDNET_SECURITY_KEY, and IMEDNET_OIDC_TOKEN on stderr."""
    from imednet.errors import AuthenticationError

    api_secret = "datadict_api_secret_val_111"  # pragma: allowlist secret
    sec_secret = "datadict_sec_secret_val_222"  # pragma: allowlist secret
    oidc_secret = "datadict_oidc_token_val_333"  # pragma: allowlist secret
    monkeypatch.setenv("IMEDNET_API_KEY", api_secret)
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", sec_secret)
    monkeypatch.setenv("IMEDNET_OIDC_TOKEN", oidc_secret)

    leak_msg = f"failure with {api_secret} and {sec_secret} and {oidc_secret}"

    # 1. from-api with AuthenticationError and unexpected RuntimeError closes SDK and redacts
    for err in (AuthenticationError(leak_msg), RuntimeError(leak_msg)):
        mock_sdk = Mock()
        with (
            patch("imednet.cli.utils.context.get_sdk", return_value=mock_sdk),
            patch("imednet.cli.datadict.load_from_api", side_effect=err),
            pytest.raises(SystemExit) as exc_api,
        ):
            app(["datadict", "from-api", "--study-key", "STUDY1"])
        assert exc_api.value.code == 1
        mock_sdk.close.assert_called_once()
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "********" in captured.err
        for secret in (api_secret, sec_secret, oidc_secret):
            assert secret not in captured.err

    # 2. File-based datadict subcommands redact secrets in exception/validation messages
    valid_dd = tmp_path / "valid_dd.json"
    valid_dd.write_text(
        json.dumps({"metadata": {"schemaVersion": "1.0.0"}, "forms": []}),
        encoding="utf-8",
    )

    subcommand_patches = [
        (
            ["datadict", "from-csv", "in.csv"],
            "imednet.cli.datadict.load_from_csv",
            RuntimeError(leak_msg),
        ),
        (
            ["datadict", "from-odm", "in.xml"],
            "imednet.cli.datadict.load_from_cdisc_odm",
            RuntimeError(leak_msg),
        ),
        (
            ["datadict", "from-redcap", "in.csv"],
            "imednet.cli.datadict.load_from_redcap",
            RuntimeError(leak_msg),
        ),
        (
            ["datadict", "to-odm", str(valid_dd)],
            "imednet.cli.datadict.to_odm_xml",
            RuntimeError(leak_msg),
        ),
        (["datadict", "validate", str(valid_dd)], "imednet.cli.datadict.validate", [leak_msg]),
    ]
    for argv, target, effect in subcommand_patches:
        kwargs = {"return_value": effect} if isinstance(effect, list) else {"side_effect": effect}
        with patch(target, **kwargs), pytest.raises(SystemExit) as exc_sub:
            app(argv)
        assert exc_sub.value.code == 1
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "********" in captured.err
        for secret in (api_secret, sec_secret, oidc_secret):
            assert secret not in captured.err


def test_cli_datadict_keyboard_interrupt_exits_130(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Ctrl+C in datadict subcommands prints Aborted by user. to stderr and exits 130."""
    with (
        patch("imednet.cli.datadict.load_from_csv", side_effect=KeyboardInterrupt()),
        pytest.raises(SystemExit) as exc_csv,
    ):
        app(["datadict", "from-csv", "some_dir"])
    assert exc_csv.value.code == 130
    cap_csv = capsys.readouterr()
    assert cap_csv.out == ""
    assert "Aborted by user." in cap_csv.err

    mock_sdk = Mock()
    with (
        patch("imednet.cli.utils.context.get_sdk", return_value=mock_sdk),
        patch("imednet.cli.datadict.load_from_api", side_effect=KeyboardInterrupt()),
        pytest.raises(SystemExit) as exc_api,
    ):
        app(["datadict", "from-api", "--study-key", "STUDY1"])
    assert exc_api.value.code == 130
    mock_sdk.close.assert_called_once()
    cap_api = capsys.readouterr()
    assert cap_api.out == ""
    assert "Aborted by user." in cap_api.err


def test_cli_from_redcap_bare_missing_filename_exits_without_traceback(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """from-redcap with a bare missing filename exits 1 with FileNotFoundError and no traceback."""
    with pytest.raises(SystemExit) as exc:
        app(["datadict", "from-redcap", "missing_bare_redcap_file"])
    assert exc.value.code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Error loading from REDCap:" in captured.err
    assert "missing_bare_redcap_file" in captured.err
    assert "Traceback" not in captured.err


def test_cli_datadict_output_confirmations_on_stderr_and_oserror_handling(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """datadict -o commands write confirmations to stderr and exit 1 cleanly on OSError."""
    odm_file = tmp_path / "sample.xml"
    odm_file.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<ODM xmlns="http://www.cdisc.org/ns/odm/v1.3">'
        '<Study OID="S1"><MetaDataVersion OID="M1">'
        '<FormDef OID="F1" Name="Form 1"/></MetaDataVersion></Study></ODM>',
        encoding="utf-8",
    )
    redcap_file = tmp_path / "sample_redcap.csv"
    redcap_file.write_text(
        '"Variable / Field Name","Form Name","Field Type","Field Label"\n'
        '"v1","demographics","text","Label 1"\n',
        encoding="utf-8",
    )
    valid_dd = tmp_path / "valid_dd.json"
    valid_dd.write_text(
        json.dumps({"metadata": {"schemaVersion": "1.0.0"}, "forms": [{"formKey": "F1"}]}),
        encoding="utf-8",
    )

    mock_sdk = Mock()
    mock_sdk.forms.list.return_value = [{"form_key": "F1", "form_name": "Form 1"}]
    mock_sdk.variables.list.return_value = []

    commands_with_outputs = [
        (["datadict", "from-csv", str(FIXTURES_DIR), "-o", str(tmp_path / "o_csv.json")], False),
        (["datadict", "from-odm", str(odm_file), "-o", str(tmp_path / "o_odm.json")], False),
        (
            ["datadict", "from-redcap", str(redcap_file), "-o", str(tmp_path / "o_rc.json")],
            False,
        ),
        (
            ["datadict", "from-api", "--study-key", "S1", "-o", str(tmp_path / "o_api.json")],
            True,
        ),
        (["datadict", "to-odm", str(valid_dd), "-o", str(tmp_path / "o_export.xml")], False),
        (["datadict", "schema", "-o", str(tmp_path / "o_schema.json")], False),
    ]

    for argv, needs_sdk in commands_with_outputs:
        if needs_sdk:
            with patch("imednet.cli.datadict.get_sdk", return_value=mock_sdk):
                app(argv)
        else:
            app(argv)
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Successfully wrote" in captured.err

    # Unwritable directory target triggers OSError -> exit 1 without traceback
    unwritable_dir = tmp_path / "dir_target"
    unwritable_dir.mkdir()
    oserror_commands = [
        (["datadict", "from-csv", str(FIXTURES_DIR), "-o", str(unwritable_dir)], False),
        (["datadict", "from-odm", str(odm_file), "-o", str(unwritable_dir)], False),
        (["datadict", "from-redcap", str(redcap_file), "-o", str(unwritable_dir)], False),
        (["datadict", "from-api", "--study-key", "S1", "-o", str(unwritable_dir)], True),
        (["datadict", "to-odm", str(valid_dd), "-o", str(unwritable_dir)], False),
        (["datadict", "schema", "-o", str(unwritable_dir)], False),
    ]
    for argv, needs_sdk in oserror_commands:
        with pytest.raises(SystemExit) as exc:
            if needs_sdk:
                with patch("imednet.cli.datadict.get_sdk", return_value=mock_sdk):
                    app(argv)
            else:
                app(argv)
        assert exc.value.code == 1
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Error" in captured.err
        assert "Traceback" not in captured.err


def test_cli_datadict_validate_json_format_and_env_var(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """datadict validate supports --format json and IMEDNET_CLI_OUTPUT_FORMAT=json."""
    valid_dd = tmp_path / "valid.json"
    valid_dd.write_text(
        json.dumps({"metadata": {"schemaVersion": "1.0.0"}, "forms": [{"formKey": "F1"}]}),
        encoding="utf-8",
    )

    app(["datadict", "validate", str(valid_dd), "--format", "json"])
    cap_ok = capsys.readouterr()
    assert cap_ok.err == ""
    payload_ok = json.loads(cap_ok.out)
    assert payload_ok["schemaVersion"] == "1.0"
    assert payload_ok["valid"] is True
    assert payload_ok["error_count"] == 0
    assert payload_ok["errors"] == []

    invalid_dd = tmp_path / "invalid.json"
    invalid_dd.write_text(json.dumps({"foo": "bar"}), encoding="utf-8")

    monkeypatch.setenv("IMEDNET_CLI_OUTPUT_FORMAT", "json")
    with pytest.raises(SystemExit) as exc_bad:
        app(["datadict", "validate", str(invalid_dd)])
    assert exc_bad.value.code == 1
    cap_bad = capsys.readouterr()
    assert cap_bad.err == ""
    payload_bad = json.loads(cap_bad.out)
    assert payload_bad["valid"] is False
    assert payload_bad["error_count"] >= 1
    assert any(
        "forms" in err or "foo" in err or "Additional" in err for err in payload_bad["errors"]
    )


def test_cli_from_csv_study_key_and_multiformat_validate_diff_to_odm(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """from-csv supports --study-key, and validate/diff/to-odm accept CSV dir, .zip, .xml, and REDCap .csv."""
    import zipfile

    # 1. Build a .zip archive from the 4-file CSV fixtures
    zip_path = tmp_path / "study_export.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        for csv_name in ("FORMS.csv", "QUESTIONS.csv", "CHOICES.csv", "BUSINESS_LOGIC.csv"):
            zf.write(FIXTURES_DIR / csv_name, arcname=csv_name)

    # 2. from-csv --study-key STUDY sets metadata.studyKey on both directory and .zip
    app(["datadict", "from-csv", str(FIXTURES_DIR), "--study-key", "STUDY"])
    cap_csv = capsys.readouterr()
    dd_from_csv = json.loads(cap_csv.out)
    assert dd_from_csv["metadata"]["studyKey"] == "STUDY"

    out_json = tmp_path / "study.json"
    app(["datadict", "from-csv", str(zip_path), "--study-key", "STUDY", "-o", str(out_json)])
    capsys.readouterr()
    assert json.loads(out_json.read_text(encoding="utf-8"))["metadata"]["studyKey"] == "STUDY"

    # Duplicate --study-key rejected by UniqueStoreAction with exit code 2
    with pytest.raises(SystemExit) as dup_exc:
        app(["datadict", "from-csv", str(FIXTURES_DIR), "--study-key", "S1", "--study-key", "S2"])
    assert dup_exc.value.code == 2
    capsys.readouterr()

    # 3. Prepare .xml ODM and REDCap .csv fixtures
    odm_path = tmp_path / "study.xml"
    app(["datadict", "to-odm", str(out_json), "-o", str(odm_path)])
    capsys.readouterr()
    assert odm_path.is_file()

    redcap_path = tmp_path / "redcap.csv"
    redcap_path.write_text(
        '"Variable / Field Name","Form Name","Field Type","Field Label",'
        '"Choices, Calculations, OR Slider Labels","Text Validation Type OR Show Slider Number","Required Field?"\n'
        '"wt","vitals","text","Weight",,"number_2dp","y"\n'
        '"pain","vitals","slider","Pain Score","0, Low | 100, High",,\n'
        '"sym","vitals","checkbox","Symptoms","0, None | 1, Cough",,\n',
        encoding="utf-8",
    )

    sources = [FIXTURES_DIR, zip_path, odm_path, redcap_path, out_json]

    # 4. validate exits 0 across CSV dir, .zip, .xml, REDCap .csv, and .json
    for src in sources:
        app(["datadict", "validate", str(src)])
        cap_val = capsys.readouterr()
        assert "Validation passed" in cap_val.out
        assert cap_val.err == ""

    # Preserve custom --schema JSON Schema validation on .json targets
    strict_custom_schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "required": ["customRequiredTopLevelField"],
    }
    custom_schema_path = tmp_path / "custom_schema.json"
    custom_schema_path.write_text(json.dumps(strict_custom_schema), encoding="utf-8")
    with pytest.raises(SystemExit) as schema_exc:
        app(["datadict", "validate", str(out_json), "--schema", str(custom_schema_path)])
    assert schema_exc.value.code == 1
    cap_schema = capsys.readouterr()
    assert "customRequiredTopLevelField" in cap_schema.err

    # 5. diff exits 0 across CSV dir, .zip, .xml, REDCap .csv, and .json
    for src in sources:
        app(["datadict", "diff", str(src), str(src), "--format", "json"])
        cap_diff = capsys.readouterr()
        diff_payload = json.loads(cap_diff.out)
        assert diff_payload["has_changes"] is False

    # Cross-format diff (CSV directory vs .zip archive)
    app(["datadict", "diff", str(FIXTURES_DIR), str(zip_path), "--format", "json"])
    cap_cross = capsys.readouterr()
    assert json.loads(cap_cross.out)["has_changes"] is False

    # 6. to-odm exits 0 across CSV dir, .zip, .xml, and REDCap .csv
    for idx, src in enumerate(sources):
        exported_xml = tmp_path / f"exported_{idx}.xml"
        app(["datadict", "to-odm", str(src), "-o", str(exported_xml)])
        cap_odm = capsys.readouterr()
        assert "Successfully wrote CDISC ODM XML" in cap_odm.err
        assert "<ODM" in exported_xml.read_text(encoding="utf-8")


def test_cli_datadict_validate_odm_13_and_132_xsd_and_strict_oid_gates(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """imednet datadict validate exits 1 in text and json modes on invalid XML and exits 0 on valid ODM 1.3 and 1.3.2 files."""
    # Valid minimal ODM 1.3 metadata snippet omitting FileOID and CreationDateTime
    minimal_odm13 = tmp_path / "minimal_13.xml"
    minimal_odm13.write_text(
        '<ODM xmlns="http://www.cdisc.org/ns/odm/v1.3">'
        '<Study OID="S1"><MetaDataVersion OID="M1">'
        '<FormDef OID="F1" Name="Form 1"/></MetaDataVersion></Study></ODM>',
        encoding="utf-8",
    )

    # Valid ODM 1.3.2 full archive
    valid_odm132 = tmp_path / "valid_132.xml"
    valid_odm132.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<ODM xmlns="http://www.cdisc.org/ns/odm/v1.3" ODMVersion="1.3.2" FileType="Snapshot" FileOID="OID.132" CreationDateTime="2026-03-15T00:00:00Z">
  <Study OID="S1">
    <GlobalVariables>
      <StudyName>S1</StudyName>
      <StudyDescription>D</StudyDescription>
      <ProtocolName>P1</ProtocolName>
    </GlobalVariables>
    <MetaDataVersion OID="MDV.1" Name="v1">
      <StudyEventDef OID="SE.1" Name="Visit 1" Repeating="No" Type="Scheduled">
        <FormRef FormOID="F.DM" Mandatory="Yes"/>
      </StudyEventDef>
      <FormDef OID="F.DM" Name="Demographics" Repeating="No">
        <ItemGroupRef ItemGroupOID="IG.DM" Mandatory="Yes"/>
      </FormDef>
      <ItemGroupDef OID="IG.DM" Name="DM" Repeating="No">
        <ItemRef ItemOID="IT.SUBJID" Mandatory="Yes"/>
      </ItemGroupDef>
      <ItemDef OID="IT.SUBJID" Name="SUBJID" DataType="text"/>
    </MetaDataVersion>
  </Study>
  <ClinicalData StudyOID="S1" MetaDataVersionOID="MDV.1">
    <SubjectData SubjectKey="SUBJ-1">
      <StudyEventData StudyEventOID="SE.1">
        <FormData FormOID="F.DM">
          <ItemGroupData ItemGroupOID="IG.DM">
            <ItemData ItemOID="IT.SUBJID" Value="001"/>
          </ItemGroupData>
        </FormData>
      </StudyEventData>
    </SubjectData>
  </ClinicalData>
</ODM>
""",
        encoding="utf-8",
    )

    for valid_path in (minimal_odm13, valid_odm132):
        app(["datadict", "validate", str(valid_path)])
        cap_txt = capsys.readouterr()
        assert "Validation passed" in cap_txt.out
        assert cap_txt.err == ""

        app(["datadict", "validate", str(valid_path), "--format", "json"])
        cap_js = capsys.readouterr()
        assert cap_js.err == ""
        parsed_js = json.loads(cap_js.out)
        assert parsed_js["valid"] is True
        assert parsed_js["error_count"] == 0

    invalid_cases: list[tuple[str, str]] = [
        (
            "bad_date_132.xml",
            valid_odm132.read_text(encoding="utf-8").replace(
                'CreationDateTime="2026-03-15T00:00:00Z"',
                'CreationDateTime="03-15-2026"',
            ),
        ),
        (
            "dangling_oid_132.xml",
            valid_odm132.read_text(encoding="utf-8").replace(
                'ItemOID="IT.SUBJID" Value="001"',
                'ItemOID="IT.DANGLING" Value="001"',
            ),
        ),
        (
            "value_isnull_132.xml",
            valid_odm132.read_text(encoding="utf-8").replace(
                'Value="001"',
                'Value="001" IsNull="Yes"',
            ),
        ),
        (
            "dangling_oid_13.xml",
            '<ODM xmlns="http://www.cdisc.org/ns/odm/v1.3">'
            '<Study OID="S1"><MetaDataVersion OID="M1">'
            '<FormDef OID="F1" Name="Form 1"><ItemGroupRef ItemGroupOID="IG.MISSING"/></FormDef>'
            "</MetaDataVersion></Study></ODM>",
        ),
        (
            "xxe_payload.xml",
            '<?xml version="1.0"?>'
            '<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
            '<ODM xmlns="http://www.cdisc.org/ns/odm/v1.3">&xxe;</ODM>',
        ),
    ]

    for filename, content in invalid_cases:
        bad_file = tmp_path / filename
        bad_file.write_text(content, encoding="utf-8")

        with pytest.raises(SystemExit) as exc_txt:
            app(["datadict", "validate", str(bad_file)])
        assert exc_txt.value.code == 1
        cap_bad_txt = capsys.readouterr()
        assert cap_bad_txt.err != ""

        with pytest.raises(SystemExit) as exc_json:
            app(["datadict", "validate", str(bad_file), "--format", "json"])
        assert exc_json.value.code == 1
        cap_bad_json = capsys.readouterr()
        payload = json.loads(cap_bad_json.out)
        assert payload["valid"] is False
        assert payload["error_count"] >= 1


def test_cli_validate_dataset_json_routing_json_output_and_secret_redaction(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """imednet datadict validate detects Dataset-JSON v1.1 files when --schema is omitted, exits 0 on valid files, and exits 1 with redacted diagnostics on invalid files."""
    api_secret = "cli_dsj_secret_token_9911"  # pragma: allowlist secret
    monkeypatch.setenv("IMEDNET_API_KEY", api_secret)

    valid_dsj = tmp_path / "ae.dataset.json"
    valid_payload = {
        "datasetJSONCreationDateTime": "2026-03-15T10:00:00Z",
        "datasetJSONVersion": "1.1.0",
        "fileOID": "OID.AE.01",
        "studyOID": "STUDY_01",
        "metaDataVersionOID": "MDV.001",
        "itemGroupOID": "IG.AE",
        "records": 1,
        "name": "AE",
        "label": "Adverse Events",
        "columns": [
            {
                "itemOID": "IT.AE.SEQ",
                "name": "AESEQ",
                "label": "Sequence Number",
                "dataType": "integer",
            },
            {
                "itemOID": "IT.AE.TERM",
                "name": "AETERM",
                "label": "Reported Term",
                "dataType": "string",
            },
        ],
        "rows": [[1, "Mild headache"]],
    }
    valid_dsj.write_text(json.dumps(valid_payload, indent=2), encoding="utf-8")

    app(["datadict", "validate", str(valid_dsj)])
    cap_ok = capsys.readouterr()
    assert cap_ok.err == ""
    assert "Validation passed" in cap_ok.out
    assert "Dataset-JSON" in cap_ok.out

    app(["datadict", "validate", str(valid_dsj), "--format", "json"])
    cap_ok_json = capsys.readouterr()
    assert cap_ok_json.err == ""
    parsed_ok = json.loads(cap_ok_json.out)
    assert parsed_ok["valid"] is True
    assert parsed_ok["error_count"] == 0

    # Invalid Dataset-JSON containing secret in bad value + bad timestamp + duplicate column
    invalid_dsj = tmp_path / "bad_ae.dataset.json"
    bad_payload = dict(valid_payload)
    bad_payload["datasetJSONCreationDateTime"] = f"bad-ts-{api_secret}"
    bad_payload["columns"] = [valid_payload["columns"][0], valid_payload["columns"][0]]
    bad_payload["rows"] = [["not_an_integer", 2]]
    invalid_dsj.write_text(json.dumps(bad_payload, indent=2), encoding="utf-8")

    with pytest.raises(SystemExit) as exc_txt:
        app(["datadict", "validate", str(invalid_dsj)])
    assert exc_txt.value.code == 1
    cap_err_txt = capsys.readouterr()
    assert cap_err_txt.out == ""
    assert "Validation failed" in cap_err_txt.err
    assert api_secret not in cap_err_txt.err
    assert "********" in cap_err_txt.err

    with pytest.raises(SystemExit) as exc_js:
        app(["datadict", "validate", str(invalid_dsj), "--format", "json"])
    assert exc_js.value.code == 1
    cap_err_js = capsys.readouterr()
    parsed_err = json.loads(cap_err_js.out)
    assert parsed_err["valid"] is False
    assert parsed_err["error_count"] >= 3
    assert all(api_secret not in err for err in parsed_err["errors"])


def test_cli_validate_rejects_standalone_imednet_csvs_and_strict_csv_redcap_errors(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """imednet datadict validate rejects standalone iMednet CSV files, invalid MM-DD-YYYY timestamps, orphan rows, and malformed REDCap CSVs with exit code 1."""
    import zipfile

    standalone_csvs = {
        "FORMS.csv": "Form Key,Form Name,Date Created\nDM,Demographics,03-15-2026\n",
        "QUESTIONS.csv": "Form Key,Variable Name,Label,Variable Type\nDM,SUBJID,Subject ID,Text\n",
        "CHOICES.csv": "Form Key,Variable Name,Choice Value,Choice Text,Position\nDM,SEX,M,Male,1\n",
        "BUSINESS_LOGIC.csv": "ID,Name,Type,Status,Form,Sequence,Logic\n1,R1,Form,Active,DM,1,\n",
    }
    for name, content in standalone_csvs.items():
        csv_path = tmp_path / name
        csv_path.write_text(content, encoding="utf-8")

        with pytest.raises(SystemExit) as exc_txt:
            app(["datadict", "validate", str(csv_path)])
        assert exc_txt.value.code == 1
        cap_txt = capsys.readouterr()
        assert "Validation failed" in cap_txt.err

        with pytest.raises(SystemExit) as exc_json:
            app(["datadict", "validate", str(csv_path), "--format", "json"])
        assert exc_json.value.code == 1
        cap_json = capsys.readouterr()
        payload = json.loads(cap_json.out)
        assert payload["valid"] is False
        assert payload["error_count"] >= 1

    # 4-file CSV directory with invalid MM-DD-YYYY timestamp fails strict validation
    bad_ts_dir = tmp_path / "bad_ts_export"
    bad_ts_dir.mkdir()
    (bad_ts_dir / "FORMS.csv").write_text(
        "Form Key,Form Name,Date Created\nDM,Demographics,2026-03-15\n",
        encoding="utf-8",
    )
    (bad_ts_dir / "QUESTIONS.csv").write_text(
        "Form Key,Variable Name,Label,Variable Type\nDM,SUBJID,Subject ID,Text\n",
        encoding="utf-8",
    )
    (bad_ts_dir / "CHOICES.csv").write_text(
        "Form Key,Variable Name,Choice Value,Choice Text,Position\n",
        encoding="utf-8",
    )
    (bad_ts_dir / "BUSINESS_LOGIC.csv").write_text(
        "ID,Name,Type,Status,Form,Sequence,Logic\n",
        encoding="utf-8",
    )
    with pytest.raises(SystemExit) as exc_dir:
        app(["datadict", "validate", str(bad_ts_dir)])
    assert exc_dir.value.code == 1
    capsys.readouterr()

    # ZIP archive with orphan QUESTIONS.csv row fails strict validation
    orphan_zip = tmp_path / "orphan_export.zip"
    with zipfile.ZipFile(orphan_zip, "w") as zf:
        zf.writestr("FORMS.csv", "Form Key,Form Name\nDM,Demographics\n")
        zf.writestr(
            "QUESTIONS.csv",
            "Form Key,Variable Name,Label,Variable Type\nMISSING_FORM,V1,Label,Text\n",
        )
        zf.writestr("CHOICES.csv", "Form Key,Variable Name,Choice Value,Choice Text,Position\n")
        zf.writestr("BUSINESS_LOGIC.csv", "ID,Name,Type,Status,Form,Sequence,Logic\n")

    with pytest.raises(SystemExit) as exc_zip:
        app(["datadict", "validate", str(orphan_zip), "--format", "json"])
    assert exc_zip.value.code == 1
    zip_payload = json.loads(capsys.readouterr().out)
    assert zip_payload["valid"] is False
    assert zip_payload["error_count"] >= 1

    # Malformed REDCap CSV (unrecognized field type) fails strict validation
    bad_redcap = tmp_path / "bad_redcap.csv"
    bad_redcap.write_text(
        "Variable / Field Name,Form Name,Section Header,Field Type,Field Label,"
        "Choices, Calculations, OR Slider Labels\n"
        "subj_id,demographics,,not_a_valid_redcap_type,Subject ID,\n",
        encoding="utf-8",
    )
    with pytest.raises(SystemExit) as exc_rc:
        app(["datadict", "validate", str(bad_redcap)])
    assert exc_rc.value.code == 1
    capsys.readouterr()


def test_cli_to_odm_preserves_multi_mdv_signatures_reference_data_and_phi_masking(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """imednet datadict to-odm preserves multi-MDV ODM archives, ReferenceData, 21 CFR Part 11 signatures, and default PHI masking."""
    source_odm = tmp_path / "source_archive.xml"
    source_odm.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<ODM xmlns="http://www.cdisc.org/ns/odm/v1.3" '
        'FileType="Snapshot" FileOID="F.MULTI" CreationDateTime="2026-03-15T10:00:00Z" ODMVersion="1.3.2">\n'
        '  <Study OID="S.MULTI">\n'
        "    <GlobalVariables>\n"
        "      <StudyName>Multi MDV Study</StudyName>\n"
        "      <StudyDescription>Desc</StudyDescription>\n"
        "      <ProtocolName>PROTO-MULTI</ProtocolName>\n"
        "    </GlobalVariables>\n"
        '    <MetaDataVersion OID="MDV.1" Name="Version 1">\n'
        '      <FormDef OID="FORM.DM" Name="Demographics" Repeating="No">\n'
        '        <ItemGroupRef ItemGroupOID="IG.DM" Mandatory="Yes" OrderNumber="1"/>\n'
        "      </FormDef>\n"
        '      <ItemGroupDef OID="IG.DM" Name="Demographics" Repeating="No" Origin="CRF">\n'
        '        <ItemRef ItemOID="IT.BRTHDAT" Mandatory="No" OrderNumber="1"/>\n'
        "      </ItemGroupDef>\n"
        '      <ItemDef OID="IT.BRTHDAT" Name="BRTHDAT" DataType="date">\n'
        '        <Question><TranslatedText xml:lang="en">Birth Date</TranslatedText></Question>\n'
        "      </ItemDef>\n"
        '      <ItemGroupDef OID="IG.REF.LAB" Name="Lab Ranges" Repeating="Yes">\n'
        '        <ItemRef ItemOID="IT.REF.HI" Mandatory="Yes" OrderNumber="1"/>\n'
        "      </ItemGroupDef>\n"
        '      <ItemDef OID="IT.REF.HI" Name="REF_HI" DataType="float"/>\n'
        "    </MetaDataVersion>\n"
        '    <MetaDataVersion OID="MDV.2" Name="Version 2">\n'
        '      <Include StudyOID="S.MULTI" MetaDataVersionOID="MDV.1"/>\n'
        '      <FormDef OID="FORM.VS" Name="Vital Signs" Repeating="No">\n'
        '        <ItemGroupRef ItemGroupOID="IG.VS" Mandatory="Yes" OrderNumber="1"/>\n'
        "      </FormDef>\n"
        '      <ItemGroupDef OID="IG.VS" Name="Vitals" Repeating="No">\n'
        '        <ItemRef ItemOID="IT.HR" Mandatory="Yes" OrderNumber="1"/>\n'
        "      </ItemGroupDef>\n"
        '      <ItemDef OID="IT.HR" Name="HR" DataType="integer"/>\n'
        "    </MetaDataVersion>\n"
        "  </Study>\n"
        '  <AdminData StudyOID="S.MULTI">\n'
        '    <User OID="USR.1"><LoginName>pi_user</LoginName></User>\n'
        '    <Location OID="LOC.1" Name="Site 01" LocationType="Site">\n'
        '      <MetaDataVersionRef StudyOID="S.MULTI" MetaDataVersionOID="MDV.2" EffectiveDate="2026-03-01"/>\n'
        "    </Location>\n"
        '    <SignatureDef OID="SIGDEF.PI" Methodology="Electronic">\n'
        "      <Meaning>Principal Investigator Approval</Meaning>\n"
        "      <LegalReason>21 CFR Part 11 attestation</LegalReason>\n"
        "    </SignatureDef>\n"
        "  </AdminData>\n"
        '  <ReferenceData StudyOID="S.MULTI" MetaDataVersionOID="MDV.1">\n'
        '    <ItemGroupData ItemGroupOID="IG.REF.LAB" ItemGroupRepeatKey="1">\n'
        '      <ItemData ItemOID="IT.REF.HI" Value="120.5"/>\n'
        "    </ItemGroupData>\n"
        "  </ReferenceData>\n"
        '  <ClinicalData StudyOID="S.MULTI" MetaDataVersionOID="MDV.2">\n'
        '    <SubjectData SubjectKey="SUBJ-01">\n'
        '      <FormData FormOID="FORM.DM">\n'
        '        <ItemGroupData ItemGroupOID="IG.DM">\n'
        '          <ItemData ItemOID="IT.BRTHDAT" Value="1980-05-20"/>\n'
        "        </ItemGroupData>\n"
        '        <Signature ID="SIG.1">\n'
        '          <UserRef UserOID="USR.1"/>\n'
        '          <LocationRef LocationOID="LOC.1"/>\n'
        '          <SignatureRef SignatureOID="SIGDEF.PI"/>\n'
        "          <DateTimeStamp>2026-03-15T09:30:00Z</DateTimeStamp>\n"
        "        </Signature>\n"
        "      </FormData>\n"
        "    </SubjectData>\n"
        "  </ClinicalData>\n"
        "</ODM>\n",
        encoding="utf-8",
    )

    out_masked = tmp_path / "out_masked.xml"
    app(["datadict", "to-odm", str(source_odm), "--output", str(out_masked)])
    capsys.readouterr()

    masked_text = out_masked.read_text(encoding="utf-8")
    assert 'MetaDataVersion OID="MDV.1"' in masked_text
    assert 'MetaDataVersion OID="MDV.2"' in masked_text
    assert "<Include " in masked_text
    assert "<SignatureDef " in masked_text
    assert "<Signature " in masked_text
    assert "<ReferenceData " in masked_text
    assert "1980-05-20" not in masked_text
    assert "***MASKED***" in masked_text

    # Output passes ODM 1.3.2 XSD + referential validation
    app(["datadict", "validate", str(out_masked)])
    assert "Validation passed" in capsys.readouterr().out

    # Also test from-odm --archive -> to-odm JSON archive round-trip
    archive_json_path = tmp_path / "archive.json"
    app(["datadict", "from-odm", str(source_odm), "--archive", "--output", str(archive_json_path)])
    capsys.readouterr()

    out_from_json = tmp_path / "out_from_archive_json.xml"
    app(["datadict", "to-odm", str(archive_json_path), "--output", str(out_from_json)])
    capsys.readouterr()
    from_json_text = out_from_json.read_text(encoding="utf-8")
    assert 'MetaDataVersion OID="MDV.1"' in from_json_text
    assert 'MetaDataVersion OID="MDV.2"' in from_json_text
    assert "***MASKED***" in from_json_text


def test_cli_validate_odm_archive_json_text_and_json_modes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """from-odm --archive followed by validate exits 0 in text and json modes, and rejects malformed archives."""
    source_odm = tmp_path / "signed_multi_mdv.xml"
    source_odm.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<ODM xmlns="http://www.cdisc.org/ns/odm/v1.3" ODMVersion="1.3.2" '
        'FileType="Snapshot" FileOID="ODM.CLI.ARCH" CreationDateTime="2026-03-15T10:00:00Z">\n'
        '  <Study OID="S.CLI">\n'
        "    <GlobalVariables>\n"
        "      <StudyName>CLI Archive Study</StudyName>\n"
        "      <StudyDescription>CLI validation test</StudyDescription>\n"
        "      <ProtocolName>S.CLI</ProtocolName>\n"
        "    </GlobalVariables>\n"
        '    <MetaDataVersion OID="MDV.1" Name="v1">\n'
        '      <FormDef OID="FORM.DM" Name="Demographics" Repeating="No">\n'
        '        <ItemGroupRef ItemGroupOID="IG.DM" OrderNumber="1" Mandatory="Yes"/>\n'
        "      </FormDef>\n"
        '      <ItemGroupDef OID="IG.DM" Name="DM Group" Repeating="No">\n'
        '        <ItemRef ItemOID="IT.SEX" OrderNumber="1" Mandatory="No"/>\n'
        "      </ItemGroupDef>\n"
        '      <ItemDef OID="IT.SEX" Name="SEX" DataType="text">\n'
        '        <Question><TranslatedText xml:lang="en">Sex</TranslatedText></Question>\n'
        "      </ItemDef>\n"
        "    </MetaDataVersion>\n"
        "  </Study>\n"
        '  <AdminData StudyOID="S.CLI">\n'
        '    <User OID="USR.1" UserType="Investigator"><LoginName>pi</LoginName></User>\n'
        '    <Location OID="LOC.1" Name="Site 1" LocationType="Site">\n'
        '      <MetaDataVersionRef StudyOID="S.CLI" MetaDataVersionOID="MDV.1" EffectiveDate="2026-01-01"/>\n'
        "    </Location>\n"
        '    <SignatureDef OID="SIGDEF.PI" Methodology="Electronic">\n'
        "      <Meaning>PI Approval</Meaning>\n"
        "      <LegalReason>21 CFR Part 11</LegalReason>\n"
        "    </SignatureDef>\n"
        "  </AdminData>\n"
        '  <ClinicalData StudyOID="S.CLI" MetaDataVersionOID="MDV.1">\n'
        '    <SubjectData SubjectKey="SUBJ-01">\n'
        '      <FormData FormOID="FORM.DM">\n'
        '        <ItemGroupData ItemGroupOID="IG.DM">\n'
        '          <ItemData ItemOID="IT.SEX" Value="F"/>\n'
        "        </ItemGroupData>\n"
        "        <Signature>\n"
        '          <UserRef UserOID="USR.1"/>\n'
        '          <LocationRef LocationOID="LOC.1"/>\n'
        '          <SignatureRef SignatureOID="SIGDEF.PI"/>\n'
        "          <DateTimeStamp>2026-03-15T09:30:00Z</DateTimeStamp>\n"
        "        </Signature>\n"
        "      </FormData>\n"
        "    </SubjectData>\n"
        "  </ClinicalData>\n"
        "</ODM>\n",
        encoding="utf-8",
    )

    archive_json = tmp_path / "extracted_archive.json"
    app(["datadict", "from-odm", str(source_odm), "--archive", "--output", str(archive_json)])
    capsys.readouterr()

    # 1. Text mode passes with ODM archive specification label
    app(["datadict", "validate", str(archive_json)])
    text_out = capsys.readouterr().out
    assert "Validation passed" in text_out
    assert "CDISC ODM 1.3.2 archive specification" in text_out

    # 2. JSON mode passes with valid=True and error_count=0
    app(["datadict", "validate", str(archive_json), "--format", "json"])
    json_out = json.loads(capsys.readouterr().out)
    assert json_out["valid"] is True
    assert json_out["error_count"] == 0
    assert json_out["errors"] == []

    # 3. Custom --schema applies to nested DataDictionary
    schema_file = tmp_path / "dd_schema.json"
    app(["datadict", "schema", "-o", str(schema_file)])
    capsys.readouterr()
    app(["datadict", "validate", str(archive_json), "--schema", str(schema_file)])
    assert "CDISC ODM 1.3.2 archive specification" in capsys.readouterr().out

    # 4. Malformed OdmArchive JSON missing dataDictionary exits 1 with actionable error
    missing_dd_file = tmp_path / "malformed_missing_dd.json"
    missing_dd_file.write_text(
        json.dumps({"fileOID": "ODM.BAD", "metaDataVersions": []}),
        encoding="utf-8",
    )
    with pytest.raises(SystemExit) as exc_missing:
        app(["datadict", "validate", str(missing_dd_file)])
    assert exc_missing.value.code == 1
    assert "dataDictionary" in capsys.readouterr().err

    # 5. Malformed OdmArchive JSON with invalid nested dataDictionary exits 1 in JSON mode
    bad_nested_file = tmp_path / "malformed_nested_dd.json"
    bad_nested_file.write_text(
        json.dumps(
            {
                "fileOID": "ODM.BAD.DD",
                "dataDictionary": {
                    "forms": [
                        {"formKey": "DM", "variables": []},
                        {"formKey": "DM", "variables": []},
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(SystemExit) as exc_nested:
        app(["datadict", "validate", str(bad_nested_file), "--format", "json"])
    assert exc_nested.value.code == 1
    nested_payload = json.loads(capsys.readouterr().out)
    assert nested_payload["valid"] is False
    assert any("Duplicate formKey 'DM'" in err for err in nested_payload["errors"])

    # 6. Standard DataDictionary and Dataset-JSON validation continue to report their own labels
    dd_file = tmp_path / "plain_dd.json"
    dd_file.write_text(
        json.dumps({"forms": [{"formKey": "DM", "variables": []}]}),
        encoding="utf-8",
    )
    app(["datadict", "validate", str(dd_file)])
    assert "data dictionary specification" in capsys.readouterr().out

    dsj_file = tmp_path / "dm.dataset.json"
    dsj_file.write_text(
        json.dumps(
            {
                "datasetJSONCreationDateTime": "2026-03-15T10:00:00Z",
                "datasetJSONVersion": "1.1.0",
                "itemGroupOID": "IG.DM",
                "records": 1,
                "name": "DM",
                "label": "Demographics",
                "columns": [
                    {
                        "itemOID": "IT.DM.USUBJID",
                        "name": "USUBJID",
                        "label": "Unique Subject Identifier",
                        "dataType": "string",
                    }
                ],
                "rows": [["SUBJ-01"]],
            }
        ),
        encoding="utf-8",
    )
    app(["datadict", "validate", str(dsj_file)])
    assert "CDISC Dataset-JSON v1.1 specification" in capsys.readouterr().out


def test_cli_from_odm_archive_masks_phi_by_default_and_honors_no_mask_phi(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """from-odm --archive scrubs AdminData, ClinicalData, AuditRecord, and Annotation by default."""
    from imednet.datadict import load_odm_archive
    from imednet.models.study_config import StudyConfiguration

    study_cfg = StudyConfiguration(
        study_key="S.PHI.ARCH",
        phi_fields=["SITE_CUSTOM_TAG"],
    )
    monkeypatch.setattr(
        "imednet.cli.utils.export.resolve_study_configuration",
        lambda sk: study_cfg if sk == "S.PHI.ARCH" else None,
    )

    odm_file = tmp_path / "phi_archive.xml"
    odm_file.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<ODM xmlns="http://www.cdisc.org/ns/odm/v1.3" ODMVersion="1.3.2" '
        'FileType="Snapshot" FileOID="ODM.PHI.ARCH" CreationDateTime="2026-03-15T10:00:00Z">\n'
        '  <Study OID="S.PHI.ARCH">\n'
        "    <GlobalVariables>\n"
        "      <StudyName>PHI Archive Study</StudyName>\n"
        "      <StudyDescription>Archive masking test</StudyDescription>\n"
        "      <ProtocolName>S.PHI.ARCH</ProtocolName>\n"
        "    </GlobalVariables>\n"
        '    <MetaDataVersion OID="MDV.1" Name="v1">\n'
        '      <FormDef OID="FORM.DM" Name="Demographics" Repeating="No">\n'
        '        <ItemGroupRef ItemGroupOID="IG.DM" OrderNumber="1" Mandatory="Yes"/>\n'
        "      </FormDef>\n"
        '      <ItemGroupDef OID="IG.DM" Name="DM Group" Repeating="No">\n'
        '        <ItemRef ItemOID="IT.BRTHDAT" OrderNumber="1" Mandatory="No"/>\n'
        '        <ItemRef ItemOID="IT.TAG" OrderNumber="2" Mandatory="No"/>\n'
        '        <ItemRef ItemOID="IT.SEX" OrderNumber="3" Mandatory="No"/>\n'
        "      </ItemGroupDef>\n"
        '      <ItemDef OID="IT.BRTHDAT" Name="BRTHDAT" DataType="date"/>\n'
        '      <ItemDef OID="IT.TAG" Name="SITE_CUSTOM_TAG" DataType="text"/>\n'
        '      <ItemDef OID="IT.SEX" Name="SEX" DataType="text"/>\n'
        "    </MetaDataVersion>\n"
        "  </Study>\n"
        '  <AdminData StudyOID="S.PHI.ARCH">\n'
        '    <User OID="USR.1" UserType="Investigator">\n'
        "      <LoginName>pi_user</LoginName>\n"
        "      <Email>pi.doctor@clinic.example</Email>\n"
        "      <Phone>555-867-5309</Phone>\n"
        "    </User>\n"
        '    <Location OID="LOC.1" Name="Site 1" LocationType="Site">\n'
        '      <MetaDataVersionRef StudyOID="S.PHI.ARCH" MetaDataVersionOID="MDV.1" EffectiveDate="2026-01-01"/>\n'
        "    </Location>\n"
        "  </AdminData>\n"
        '  <ClinicalData StudyOID="S.PHI.ARCH" MetaDataVersionOID="MDV.1">\n'
        '    <SubjectData SubjectKey="SUBJ-01">\n'
        '      <FormData FormOID="FORM.DM">\n'
        '        <ItemGroupData ItemGroupOID="IG.DM">\n'
        '          <ItemData ItemOID="IT.BRTHDAT" Value="1980-05-20"/>\n'
        '          <ItemData ItemOID="IT.TAG" Value="CUSTOM-PHI-777"/>\n'
        '          <ItemData ItemOID="IT.SEX" Value="F"/>\n'
        "        </ItemGroupData>\n"
        "      </FormData>\n"
        "    </SubjectData>\n"
        "    <AuditRecords>\n"
        '      <AuditRecord ID="AR.1">\n'
        '        <UserRef UserOID="USR.1"/>\n'
        '        <LocationRef LocationOID="LOC.1"/>\n'
        "        <DateTimeStamp>2026-03-15T10:05:00Z</DateTimeStamp>\n"
        "        <ReasonForChange>Updated email=patient@clinic.example and ssn=123-45-6789</ReasonForChange>\n"
        "      </AuditRecord>\n"
        "    </AuditRecords>\n"
        "    <Annotations>\n"
        '      <Annotation SeqNum="1" ID="ANN.1">\n'
        "        <Comment>Query for dob=1980-05-20 SITE_CUSTOM_TAG=CUSTOM-PHI-777</Comment>\n"
        "      </Annotation>\n"
        "    </Annotations>\n"
        "  </ClinicalData>\n"
        "</ODM>\n",
        encoding="utf-8",
    )

    # Programmatic load_odm_archive remains raw/unmasked
    raw_sdk_archive = load_odm_archive(odm_file)
    assert raw_sdk_archive.admin_data[0].users[0].email == "pi.doctor@clinic.example"
    assert (
        raw_sdk_archive.clinical_data[0].subjects[0].forms[0].item_groups[0].items[0].value
        == "1980-05-20"
    )

    # 1. Default CLI from-odm --archive masks PHI across AdminData, ClinicalData, AuditRecord, Annotation
    masked_out = tmp_path / "masked_archive.json"
    app(["datadict", "from-odm", str(odm_file), "--archive", "-o", str(masked_out)])
    capsys.readouterr()
    masked_text = masked_out.read_text(encoding="utf-8")
    for leaked in (
        "pi.doctor@clinic.example",
        "555-867-5309",
        "1980-05-20",
        "CUSTOM-PHI-777",
        "patient@clinic.example",
        "123-45-6789",
    ):
        assert leaked not in masked_text
    assert "***MASKED***" in masked_text
    masked_payload = json.loads(masked_text)
    assert masked_payload["clinicalData"][0]["subjects"][0]["subjectKey"] == "SUBJ-01"
    items = masked_payload["clinicalData"][0]["subjects"][0]["forms"][0]["itemGroups"][0]["items"]
    assert items[0]["value"] == "***MASKED***"
    assert items[1]["value"] == "***MASKED***"
    assert items[2]["value"] == "F"

    # 2. --no-mask-phi restores raw archive values
    unmasked_out = tmp_path / "unmasked_archive.json"
    app(
        [
            "datadict",
            "from-odm",
            str(odm_file),
            "--archive",
            "--no-mask-phi",
            "-o",
            str(unmasked_out),
        ]
    )
    capsys.readouterr()
    unmasked_text = unmasked_out.read_text(encoding="utf-8")
    assert "pi.doctor@clinic.example" in unmasked_text
    assert "555-867-5309" in unmasked_text
    assert "1980-05-20" in unmasked_text
    assert "CUSTOM-PHI-777" in unmasked_text

    # 3. Metadata-only from-odm (without --archive) is unchanged by --mask-phi / --no-mask-phi
    meta_default = tmp_path / "meta_default.json"
    meta_nomask = tmp_path / "meta_nomask.json"
    app(["datadict", "from-odm", str(odm_file), "-o", str(meta_default)])
    capsys.readouterr()
    app(["datadict", "from-odm", str(odm_file), "--no-mask-phi", "-o", str(meta_nomask)])
    capsys.readouterr()
    meta_default_payload = json.loads(meta_default.read_text(encoding="utf-8"))
    meta_nomask_payload = json.loads(meta_nomask.read_text(encoding="utf-8"))
    assert meta_default_payload["metadata"].pop("generatedAt")
    assert meta_nomask_payload["metadata"].pop("generatedAt")
    assert meta_default_payload == meta_nomask_payload


def test_cli_validate_collects_all_redcap_errors_in_one_pass(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """imednet datadict validate reports all five distinct REDCap errors in text and JSON output."""
    redcap_csv = tmp_path / "five_errors.csv"
    redcap_csv.write_text(
        '"Variable / Field Name","Form Name","Field Type","Field Label",'
        '"Text Validation Type OR Show Slider Number","Text Validation Min","Text Validation Max"\n'
        '"v1","dm","bad_type_1","Bad Type 1",,,\n'
        '"v2","dm","bad_type_2","Bad Type 2",,,\n'
        '"v3","","text","Missing Form",,,\n'
        '"","dm","text","Missing Var",,,\n'
        '"v4","dm","text","Inverted Bounds","integer","100","10"\n',
        encoding="utf-8",
    )

    with pytest.raises(SystemExit) as exc_txt:
        app(["datadict", "validate", str(redcap_csv)])
    assert exc_txt.value.code == 1
    cap_txt = capsys.readouterr()
    assert "Validation failed with 5 error(s):" in cap_txt.err
    assert "bad_type_1" in cap_txt.err
    assert "bad_type_2" in cap_txt.err
    assert "default_form" in cap_txt.err
    assert "missing variable/field name" in cap_txt.err
    assert "Inverted" in cap_txt.err or "minimum" in cap_txt.err.lower()

    with pytest.raises(SystemExit) as exc_json:
        app(["datadict", "validate", str(redcap_csv), "--format", "json"])
    assert exc_json.value.code == 1
    cap_json = capsys.readouterr()
    payload = json.loads(cap_json.out)
    assert payload["schemaVersion"] == "1.0"
    assert payload["valid"] is False
    assert payload["error_count"] == 5
    assert len(payload["errors"]) == 5


def test_cli_validate_reports_all_missing_csv_files_in_one_pass(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """imednet datadict validate reports all missing CSV files for incomplete directory and ZIP inputs."""
    import zipfile

    partial_dir = tmp_path / "only_forms_dir"
    partial_dir.mkdir()
    (partial_dir / "FORMS.csv").write_text(
        "Form Key,Form Name\nDM,Demographics\n", encoding="utf-8"
    )

    with pytest.raises(SystemExit) as exc_dir_txt:
        app(["datadict", "validate", str(partial_dir)])
    assert exc_dir_txt.value.code == 1
    cap_dir_txt = capsys.readouterr()
    assert "Validation failed with 3 error(s):" in cap_dir_txt.err
    for fname in ("QUESTIONS.csv", "CHOICES.csv", "BUSINESS_LOGIC.csv"):
        assert fname in cap_dir_txt.err

    with pytest.raises(SystemExit) as exc_dir_json:
        app(["datadict", "validate", str(partial_dir), "--format", "json"])
    assert exc_dir_json.value.code == 1
    dir_payload = json.loads(capsys.readouterr().out)
    assert dir_payload["schemaVersion"] == "1.0"
    assert dir_payload["valid"] is False
    assert dir_payload["error_count"] == 3
    for fname in ("QUESTIONS.csv", "CHOICES.csv", "BUSINESS_LOGIC.csv"):
        assert any(fname in err for err in dir_payload["errors"])

    partial_zip = tmp_path / "only_forms.zip"
    with zipfile.ZipFile(partial_zip, "w") as zf:
        zf.writestr("FORMS.csv", "Form Key,Form Name\nDM,Demographics\n")

    with pytest.raises(SystemExit) as exc_zip_json:
        app(["datadict", "validate", str(partial_zip), "--format", "json"])
    assert exc_zip_json.value.code == 1
    zip_payload = json.loads(capsys.readouterr().out)
    assert zip_payload["valid"] is False
    assert zip_payload["error_count"] == 3
    for fname in ("QUESTIONS.csv", "CHOICES.csv", "BUSINESS_LOGIC.csv"):
        assert any(fname in err for err in zip_payload["errors"])


def test_cli_validate_odm_xml_collects_all_warnings_and_schema_errors_in_one_pass(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """imednet datadict validate collects all ODM loader warnings and schema errors in one pass."""
    bad_odm13 = tmp_path / "multi_issue_odm13.xml"
    bad_odm13.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<ODM xmlns="http://www.cdisc.org/ns/odm/v1.3" '
        'FileType="Snapshot" FileOID="F.MULTI" CreationDateTime="2026-03-15T10:00:00Z" ODMVersion="1.3">\n'
        '  <Study OID="S.MULTI">\n'
        '    <MetaDataVersion OID="MDV.1" Name="V1">\n'
        '      <FormDef OID="F.DM" Name="Demographics" Repeating="No">\n'
        '        <ItemGroupRef ItemGroupOID="IG.DM" Mandatory="Yes"/>\n'
        '        <ItemGroupRef ItemGroupOID="IG.MISSING_1" Mandatory="No"/>\n'
        '        <ItemGroupRef ItemGroupOID="IG.MISSING_2" Mandatory="No"/>\n'
        "      </FormDef>\n"
        '      <ItemGroupDef OID="IG.DM" Name="DM Group" Repeating="No">\n'
        '        <ItemRef ItemOID="IT.BADTYPE" Mandatory="No"/>\n'
        '        <ItemRef ItemOID="IT.BOUNDS" Mandatory="No"/>\n'
        "      </ItemGroupDef>\n"
        '      <ItemDef OID="IT.BADTYPE" Name="BADTYPE" DataType="geometric_polygon"/>\n'
        '      <ItemDef OID="IT.BOUNDS" Name="BOUNDS" DataType="integer">\n'
        '        <RangeCheck Comparator="GE" SoftHard="Hard"><CheckValue>100</CheckValue></RangeCheck>\n'
        '        <RangeCheck Comparator="LE" SoftHard="Hard"><CheckValue>10</CheckValue></RangeCheck>\n'
        "      </ItemDef>\n"
        "    </MetaDataVersion>\n"
        "  </Study>\n"
        "</ODM>\n",
        encoding="utf-8",
    )

    with pytest.raises(SystemExit) as exc_13:
        app(["datadict", "validate", str(bad_odm13), "--format", "json"])
    assert exc_13.value.code == 1
    payload_13 = json.loads(capsys.readouterr().out)
    assert payload_13["valid"] is False
    errs_13 = payload_13["errors"]
    assert any("IG.MISSING_1" in e for e in errs_13)
    assert any("IG.MISSING_2" in e for e in errs_13)
    assert any("geometric_polygon" in e for e in errs_13)
    assert any("Inverted" in e or "minimum" in e.lower() for e in errs_13)
    # Ensure loader warnings are not duplicated with [metadata.validationWarnings.*]
    assert not any(e.startswith("[metadata.validationWarnings.") for e in errs_13)

    bad_odm132 = tmp_path / "multi_issue_odm132.xml"
    bad_odm132.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<ODM xmlns="http://www.cdisc.org/ns/odm/v1.3" '
        'FileType="Snapshot" FileOID="F.ARCH" CreationDateTime="2026-03-15T10:00:00Z" ODMVersion="1.3.2">\n'
        '  <Study OID="S.ARCH">\n'
        "    <GlobalVariables>\n"
        "      <StudyName>Archive Study</StudyName>\n"
        "      <StudyDescription>Desc</StudyDescription>\n"
        "      <ProtocolName>PROTO</ProtocolName>\n"
        "    </GlobalVariables>\n"
        '    <MetaDataVersion OID="MDV.1" Name="V1">\n'
        '      <FormDef OID="F.DM" Name="Demographics" Repeating="No">\n'
        '        <ItemGroupRef ItemGroupOID="IG.DM" Mandatory="Yes"/>\n'
        '        <ItemGroupRef ItemGroupOID="IG.MISSING_ARCH" Mandatory="No"/>\n'
        "      </FormDef>\n"
        '      <ItemGroupDef OID="IG.DM" Name="DM Group" Repeating="No">\n'
        '        <ItemRef ItemOID="IT.SUBJID" Mandatory="Yes"/>\n'
        "      </ItemGroupDef>\n"
        '      <ItemDef OID="IT.SUBJID" Name="SUBJID" DataType="text"/>\n'
        "    </MetaDataVersion>\n"
        "  </Study>\n"
        '  <ClinicalData StudyOID="S.ARCH" MetaDataVersionOID="MDV.1">\n'
        '    <SubjectData SubjectKey="SUBJ-1">\n'
        '      <FormData FormOID="F.DM">\n'
        '        <ItemGroupData ItemGroupOID="IG.DM">\n'
        '          <ItemData ItemOID="IT.DANGLING_1" Value="001"/>\n'
        '          <ItemData ItemOID="IT.DANGLING_2" Value="002"/>\n'
        "        </ItemGroupData>\n"
        "      </FormData>\n"
        "    </SubjectData>\n"
        "  </ClinicalData>\n"
        "</ODM>\n",
        encoding="utf-8",
    )

    with pytest.raises(SystemExit) as exc_132:
        app(["datadict", "validate", str(bad_odm132), "--format", "json"])
    assert exc_132.value.code == 1
    payload_132 = json.loads(capsys.readouterr().out)
    assert payload_132["valid"] is False
    errs_132 = payload_132["errors"]
    assert any("IG.MISSING_ARCH" in e for e in errs_132)
    assert any("IT.DANGLING_1" in e for e in errs_132)
    assert any("IT.DANGLING_2" in e for e in errs_132)


def test_cli_from_redcap_fails_loudly_on_missing_headers_and_zero_forms(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """imednet datadict from-redcap exits 1 with clear stderr and no output on missing headers or zero forms."""
    bad_headers_csv = tmp_path / "missing_headers.csv"
    bad_headers_csv.write_text("ColA,ColB\nval1,val2\n", encoding="utf-8")
    out_file = tmp_path / "should_not_exist.json"

    with pytest.raises(SystemExit) as exc_hdr:
        app(["datadict", "from-redcap", str(bad_headers_csv), "-o", str(out_file)])
    assert exc_hdr.value.code == 1
    cap_hdr = capsys.readouterr()
    assert cap_hdr.out == ""
    assert not out_file.exists()
    assert "Variable / Field Name" in cap_hdr.err
    assert "Field Type" in cap_hdr.err

    zero_forms_csv = tmp_path / "zero_forms.csv"
    zero_forms_csv.write_text(
        '"Variable / Field Name","Form Name","Field Type","Field Label"\n'
        '"","dm","text","Missing var name"\n',
        encoding="utf-8",
    )
    out_zero = tmp_path / "zero_forms_out.json"
    with pytest.raises(SystemExit) as exc_zero:
        app(["datadict", "from-redcap", str(zero_forms_csv), "-o", str(out_zero)])
    assert exc_zero.value.code == 1
    cap_zero = capsys.readouterr()
    assert cap_zero.out == ""
    assert not out_zero.exists()
    assert "zero forms" in cap_zero.err


def test_cli_from_redcap_prints_non_fatal_warnings_to_stderr_with_clean_stdout_json(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """imednet datadict from-redcap prints non-fatal warnings to stderr while emitting valid JSON."""
    warn_csv = tmp_path / "warnings.csv"
    warn_csv.write_text(
        '"Variable / Field Name","Form Name","Field Type","Field Label","ExtraCustomCol"\n'
        '"subj_id","","text","Subject ID","custom_val"\n',
        encoding="utf-8",
    )

    # 1. stdout mode: stdout must remain strictly valid JSON while warnings go to stderr
    app(["datadict", "from-redcap", str(warn_csv)])
    cap_stdout = capsys.readouterr()
    parsed = json.loads(cap_stdout.out)
    assert parsed["forms"][0]["formKey"] == "default_form"
    assert "validation warning(s)" in cap_stdout.err
    assert "ExtraCustomCol" in cap_stdout.err
    assert "default_form" in cap_stdout.err

    # 2. -o file mode: file is written and warnings go to stderr
    out_json = tmp_path / "warn_out.json"
    app(["datadict", "from-redcap", str(warn_csv), "-o", str(out_json)])
    cap_file = capsys.readouterr()
    assert cap_file.out == ""
    assert out_json.exists()
    assert json.loads(out_json.read_text(encoding="utf-8"))["forms"][0]["formKey"] == "default_form"
    assert "ExtraCustomCol" in cap_file.err
    assert "Successfully wrote data dictionary" in cap_file.err


def test_datadict_get_sdk_delegates_dynamically_to_context_module(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """imednet.cli.datadict.get_sdk resolves imednet.cli.utils.context.get_sdk dynamically."""
    import imednet.cli.datadict as datadict_cli
    import imednet.cli.utils.context as context_mod

    sdk_a = Mock(name="sdk_a")
    sdk_b = Mock(name="sdk_b")
    sdk_direct = Mock(name="sdk_direct")

    monkeypatch.setattr(context_mod, "get_sdk", lambda: sdk_a)
    assert datadict_cli.get_sdk() is sdk_a

    # Subsequent patches to imednet.cli.utils.context.get_sdk are observed immediately
    # without capturing a stale import-time binding.
    monkeypatch.setattr(context_mod, "get_sdk", lambda: sdk_b)
    assert datadict_cli.get_sdk() is sdk_b

    # Direct patching of imednet.cli.datadict.get_sdk continues to take precedence.
    monkeypatch.setattr(datadict_cli, "get_sdk", lambda: sdk_direct)
    assert datadict_cli.get_sdk() is sdk_direct
