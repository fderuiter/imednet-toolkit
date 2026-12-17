"""Unit tests for the read-only branch-protection drift verification script."""

from __future__ import annotations

import io
import json
from pathlib import Path
from unittest.mock import patch

import pytest
from scripts import verify_branch_protection as vbp

LEGACY_SEVEN_CHECKS = [
    "Workspace Quality & Security",
    "Semantic PR Title",
    "Plan CI Execution",
    "Build Distribution",
    "Hermetic Integration Sandbox",
    "Validate Package Consumption",
    "Build Documentation",
]


def _branch_rules_payload(
    contexts: list[str], *, ruleset_id: int = 5921443
) -> list[dict[str, object]]:
    return [
        {
            "type": "required_status_checks",
            "ruleset_source_type": "Repository",
            "ruleset_source": "fderuiter/imednet-toolkit",
            "ruleset_id": ruleset_id,
            "parameters": {
                "strict_required_status_checks_policy": False,
                "required_status_checks": [{"context": ctx} for ctx in contexts],
            },
        }
    ]


def _ruleset_payload(
    contexts: list[str],
    *,
    ruleset_id: int = 5921443,
    enforcement: str = "active",
) -> dict[str, object]:
    return {
        "id": ruleset_id,
        "name": "Protect main",
        "enforcement": enforcement,
        "rules": [
            {
                "type": "required_status_checks",
                "parameters": {
                    "required_status_checks": [{"context": ctx} for ctx in contexts],
                },
            }
        ],
    }


def test_load_default_branch_protection_contract() -> None:
    contract = vbp.load_branch_protection_contract()
    assert contract.branch == "main"
    assert contract.ruleset_id == 5921443
    assert contract.ruleset_name == "Protect main"
    assert contract.contexts == ("CI Gate", "Semantic PR Title")


def test_load_contract_rejects_duplicate_or_malformed_entries(tmp_path: Path) -> None:
    bad_cfg = tmp_path / "bad.json"
    bad_cfg.write_text(
        json.dumps(
            {
                "branch": "main",
                "ruleset_id": 5921443,
                "ruleset_name": "Protect main",
                "required_status_checks": [
                    {
                        "context": "CI Gate",
                        "workflow": ".github/workflows/ci.yml",
                        "job_id": "ci-gate",
                    },
                    {
                        "context": "CI Gate",
                        "workflow": ".github/workflows/ci.yml",
                        "job_id": "ci-gate",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Duplicate check context"):
        vbp.load_branch_protection_contract(bad_cfg)


def test_compare_passes_when_consolidated_checks_present() -> None:
    contract = vbp.load_branch_protection_contract()
    payload = _branch_rules_payload(["CI Gate", "Semantic PR Title"])

    report = vbp.compare_required_checks(contract, payload, ruleset_id=5921443, exact=True)
    assert report.ok is True
    assert report.missing == ()
    assert report.extra == ()
    assert report.errors == ()


def test_compare_fails_when_ci_gate_is_missing_from_ruleset_5921443() -> None:
    contract = vbp.load_branch_protection_contract()
    payload = _branch_rules_payload(LEGACY_SEVEN_CHECKS)

    report = vbp.compare_required_checks(contract, payload, ruleset_id=5921443)
    assert report.ok is False
    assert report.missing == ("CI Gate",)
    assert "Workspace Quality & Security" in report.extra


def test_compare_fails_when_semantic_pr_title_is_missing() -> None:
    contract = vbp.load_branch_protection_contract()
    payload = _branch_rules_payload(["CI Gate"])

    report = vbp.compare_required_checks(contract, payload, ruleset_id=5921443)
    assert report.ok is False
    assert report.missing == ("Semantic PR Title",)


def test_compare_cutover_transition_state_passes_non_exact_and_fails_exact() -> None:
    contract = vbp.load_branch_protection_contract()
    payload = _branch_rules_payload(["CI Gate", *LEGACY_SEVEN_CHECKS])

    non_exact = vbp.compare_required_checks(contract, payload, ruleset_id=5921443, exact=False)
    assert non_exact.ok is True
    assert non_exact.missing == ()
    assert len(non_exact.extra) == 6

    exact = vbp.compare_required_checks(contract, payload, ruleset_id=5921443, exact=True)
    assert exact.ok is False
    assert any("Unexpected extra required status checks" in err for err in exact.errors)


def test_compare_fails_when_expected_ruleset_id_not_active() -> None:
    contract = vbp.load_branch_protection_contract()
    payload = _branch_rules_payload(["CI Gate", "Semantic PR Title"], ruleset_id=9999999)

    report = vbp.compare_required_checks(contract, payload, ruleset_id=5921443)
    assert report.ok is False
    assert any("Ruleset 5921443 was not found" in err for err in report.errors)
    assert report.missing == ("CI Gate", "Semantic PR Title")


def test_compare_ruleset_object_requires_active_enforcement() -> None:
    contract = vbp.load_branch_protection_contract()
    inactive = _ruleset_payload(["CI Gate", "Semantic PR Title"], enforcement="evaluate")

    report = vbp.compare_required_checks(contract, inactive, ruleset_id=5921443)
    assert report.ok is False
    assert any("enforcement 'active'" in err for err in report.errors)

    active = _ruleset_payload(["CI Gate", "Semantic PR Title"], enforcement="active")
    ok_report = vbp.compare_required_checks(contract, active, ruleset_id=5921443, exact=True)
    assert ok_report.ok is True


def test_build_rules_api_url_supports_branch_rules_and_ruleset() -> None:
    assert (
        vbp.build_rules_api_url(
            api_base_url="https://api.github.com/",
            repo="fderuiter/imednet-toolkit",
            branch="main",
            ruleset_id=5921443,
            source="branch-rules",
        )
        == "https://api.github.com/repos/fderuiter/imednet-toolkit/rules/branches/main"
    )
    assert (
        vbp.build_rules_api_url(
            api_base_url="https://api.github.com",
            repo="fderuiter/imednet-toolkit",
            branch="main",
            ruleset_id=5921443,
            source="ruleset",
        )
        == "https://api.github.com/repos/fderuiter/imednet-toolkit/rulesets/5921443"
    )


def test_fetch_github_rules_payload_uses_read_only_get_request() -> None:
    captured: dict[str, object] = {}

    class _FakeResponse(io.BytesIO):
        def __enter__(self) -> _FakeResponse:
            return self

        def __exit__(self, *args: object) -> None:
            return None

    def _fake_urlopen(req: object, timeout: float = 30.0) -> _FakeResponse:
        captured["method"] = getattr(req, "method", None)
        captured["url"] = getattr(req, "full_url", None)
        captured["headers"] = dict(getattr(req, "headers", {}))
        captured["timeout"] = timeout
        return _FakeResponse(
            json.dumps(_branch_rules_payload(["CI Gate", "Semantic PR Title"])).encode("utf-8")
        )

    with patch(
        "scripts.verify_branch_protection.urllib.request.urlopen", side_effect=_fake_urlopen
    ):
        payload = vbp.fetch_github_rules_payload(
            "https://api.github.com/repos/fderuiter/imednet-toolkit/rules/branches/main",
            token="ghs_example_token",  # pragma: allowlist secret
            timeout=15.0,
        )

    assert isinstance(payload, list)
    assert captured["method"] == "GET"
    assert captured["timeout"] == 15.0
    headers = {k.lower(): v for k, v in captured["headers"].items()}  # type: ignore[union-attr]
    assert headers["authorization"] == "Bearer ghs_example_token"


def test_cli_main_with_rules_json_snapshot(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ok_snapshot = tmp_path / "ok.json"
    ok_snapshot.write_text(
        json.dumps(_branch_rules_payload(["CI Gate", "Semantic PR Title"])),
        encoding="utf-8",
    )
    assert vbp.main(["--rules-json", str(ok_snapshot), "--exact"]) == 0
    assert "match the canonical contract" in capsys.readouterr().out

    drifted_snapshot = tmp_path / "drifted.json"
    drifted_snapshot.write_text(
        json.dumps(_branch_rules_payload(LEGACY_SEVEN_CHECKS)),
        encoding="utf-8",
    )
    assert vbp.main(["--rules-json", str(drifted_snapshot)]) == 1
    assert "Missing required checks:  CI Gate" in capsys.readouterr().err

    transition_snapshot = tmp_path / "transition.json"
    transition_snapshot.write_text(
        json.dumps(_branch_rules_payload(["CI Gate", *LEGACY_SEVEN_CHECKS])),
        encoding="utf-8",
    )
    assert vbp.main(["--rules-json", str(transition_snapshot)]) == 0
    transition_non_exact = capsys.readouterr()
    assert "Extra active checks:" in transition_non_exact.out
    assert transition_non_exact.err == ""

    assert vbp.main(["--rules-json", str(transition_snapshot), "--exact"]) == 1
    assert "Unexpected extra required status checks configured:" in capsys.readouterr().err
