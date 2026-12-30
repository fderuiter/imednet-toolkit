"""Unit tests for the read-only branch-protection drift verification script."""

from __future__ import annotations

import io
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from scripts import verify_branch_protection as vbp

CANONICAL_SEVEN_CHECKS = [
    "Workspace Quality & Security",
    "Semantic PR Title",
    "Plan CI Execution",
    "Build Distribution",
    "Hermetic Integration Sandbox",
    "Validate Package Consumption",
    "Build Documentation",
]

CONSOLIDATED_TWO_CHECKS = [
    "CI Gate",
    "Semantic PR Title",
]

MISSING_SIX_FROM_CONSOLIDATED = tuple(
    ctx for ctx in CANONICAL_SEVEN_CHECKS if ctx != "Semantic PR Title"
)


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
    assert contract.contexts == tuple(CANONICAL_SEVEN_CHECKS)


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


def test_compare_passes_when_canonical_checks_present() -> None:
    contract = vbp.load_branch_protection_contract()
    payload = _branch_rules_payload(CANONICAL_SEVEN_CHECKS)

    report = vbp.compare_required_checks(contract, payload, ruleset_id=5921443, exact=True)
    assert report.ok is True
    assert report.missing == ()
    assert report.extra == ()
    assert report.errors == ()


def test_compare_fails_when_canonical_checks_are_missing_from_ruleset_5921443() -> None:
    contract = vbp.load_branch_protection_contract()
    payload = _branch_rules_payload(CONSOLIDATED_TWO_CHECKS)

    report = vbp.compare_required_checks(contract, payload, ruleset_id=5921443)
    assert report.ok is False
    assert report.missing == MISSING_SIX_FROM_CONSOLIDATED
    assert report.extra == ("CI Gate",)


def test_compare_fails_when_semantic_pr_title_is_missing() -> None:
    contract = vbp.load_branch_protection_contract()
    payload = _branch_rules_payload(list(MISSING_SIX_FROM_CONSOLIDATED))

    report = vbp.compare_required_checks(contract, payload, ruleset_id=5921443)
    assert report.ok is False
    assert report.missing == ("Semantic PR Title",)


def test_compare_cutover_transition_state_passes_non_exact_and_fails_exact() -> None:
    contract = vbp.load_branch_protection_contract()
    payload = _branch_rules_payload(["CI Gate", *CANONICAL_SEVEN_CHECKS])

    non_exact = vbp.compare_required_checks(contract, payload, ruleset_id=5921443, exact=False)
    assert non_exact.ok is True
    assert non_exact.missing == ()
    assert non_exact.extra == ("CI Gate",)

    exact = vbp.compare_required_checks(contract, payload, ruleset_id=5921443, exact=True)
    assert exact.ok is False
    assert any("Unexpected extra required status checks" in err for err in exact.errors)


def test_compare_fails_when_expected_ruleset_id_not_active() -> None:
    contract = vbp.load_branch_protection_contract()
    payload = _branch_rules_payload(CANONICAL_SEVEN_CHECKS, ruleset_id=9999999)

    report = vbp.compare_required_checks(contract, payload, ruleset_id=5921443)
    assert report.ok is False
    assert any("Ruleset 5921443 was not found" in err for err in report.errors)
    assert report.missing == tuple(CANONICAL_SEVEN_CHECKS)


def test_compare_ruleset_object_requires_active_enforcement() -> None:
    contract = vbp.load_branch_protection_contract()
    inactive = _ruleset_payload(CANONICAL_SEVEN_CHECKS, enforcement="evaluate")

    report = vbp.compare_required_checks(contract, inactive, ruleset_id=5921443)
    assert report.ok is False
    assert any("enforcement 'active'" in err for err in report.errors)

    active = _ruleset_payload(CANONICAL_SEVEN_CHECKS, enforcement="active")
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
    raw_headers = captured["headers"]
    assert isinstance(raw_headers, dict)
    headers = {str(k).lower(): v for k, v in raw_headers.items()}
    assert headers["authorization"] == "Bearer ghs_example_token"


def test_cli_main_with_rules_json_snapshot(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ok_snapshot = tmp_path / "ok.json"
    ok_snapshot.write_text(
        json.dumps(_branch_rules_payload(CANONICAL_SEVEN_CHECKS)),
        encoding="utf-8",
    )
    assert vbp.main(["--rules-json", str(ok_snapshot), "--exact"]) == 0
    assert "match the canonical contract" in capsys.readouterr().out

    drifted_snapshot = tmp_path / "drifted.json"
    drifted_snapshot.write_text(
        json.dumps(_branch_rules_payload(CONSOLIDATED_TWO_CHECKS)),
        encoding="utf-8",
    )
    assert vbp.main(["--rules-json", str(drifted_snapshot)]) == 1
    assert "Missing required checks:  Workspace Quality & Security" in capsys.readouterr().err

    transition_snapshot = tmp_path / "transition.json"
    transition_snapshot.write_text(
        json.dumps(_branch_rules_payload(["CI Gate", *CANONICAL_SEVEN_CHECKS])),
        encoding="utf-8",
    )
    assert vbp.main(["--rules-json", str(transition_snapshot)]) == 0
    transition_non_exact = capsys.readouterr()
    assert "Extra active checks:" in transition_non_exact.out
    assert transition_non_exact.err == ""

    assert vbp.main(["--rules-json", str(transition_snapshot), "--exact"]) == 1
    assert "Unexpected extra required status checks configured:" in capsys.readouterr().err


def _full_live_ruleset_payload(
    contexts: list[str],
    *,
    ruleset_id: int = 5921443,
    enforcement: str = "active",
    include_status_checks_rule: bool = True,
) -> dict[str, Any]:
    """Build a realistic live GitHub ruleset payload matching Protect main."""
    rules: list[dict[str, Any]] = [
        {"type": "deletion"},
        {"type": "non_fast_forward"},
        {"type": "creation"},
        {"type": "required_linear_history"},
        {
            "type": "pull_request",
            "parameters": {
                "required_approving_review_count": 1,
                "dismiss_stale_reviews_on_push": True,
                "allowed_merge_methods": ["squash"],
            },
        },
        {
            "type": "code_scanning",
            "parameters": {
                "code_scanning_tools": [
                    {
                        "tool": "CodeQL",
                        "security_alerts_threshold": "high_or_higher",
                        "alerts_threshold": "errors",
                    }
                ]
            },
        },
    ]
    if include_status_checks_rule:
        rules.append(
            {
                "type": "required_status_checks",
                "parameters": {
                    "strict_required_status_checks_policy": True,
                    "do_not_enforce_on_create": False,
                    "required_status_checks": [
                        {
                            "context": ctx,
                            "integration_id": vbp.GITHUB_ACTIONS_INTEGRATION_ID,
                        }
                        for ctx in contexts
                    ],
                },
            }
        )
    return {
        "id": ruleset_id,
        "name": "Protect main",
        "target": "branch",
        "source_type": "Repository",
        "source": "fderuiter/imednet-toolkit",
        "enforcement": enforcement,
        "conditions": {
            "ref_name": {
                "include": ["~DEFAULT_BRANCH"],
                "exclude": [],
            }
        },
        "bypass_actors": [
            {
                "actor_id": 5,
                "actor_type": "RepositoryRole",
                "bypass_mode": "always",
            }
        ],
        "rules": rules,
        "node_id": "RRS_example",
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-12-13T21:20:20.978Z",
        "_links": {
            "self": {
                "href": "https://api.github.com/repos/fderuiter/imednet-toolkit/rulesets/5921443"
            }
        },
    }


def test_reconciliation_plan_preserves_all_non_status_check_rules_and_metadata() -> None:
    contract = vbp.load_branch_protection_contract()
    live = _full_live_ruleset_payload(CONSOLIDATED_TWO_CHECKS)
    original_snapshot = json.loads(json.dumps(live))

    plan = vbp.build_ruleset_reconciliation_plan(contract, live, mode="exact")

    assert live == original_snapshot
    assert plan.additions == MISSING_SIX_FROM_CONSOLIDATED
    assert plan.removals == ("CI Gate",)
    assert plan.planned == tuple(CANONICAL_SEVEN_CHECKS)
    assert plan.has_changes is True

    put_payload = plan.payload
    assert set(put_payload) == {
        "name",
        "target",
        "enforcement",
        "conditions",
        "bypass_actors",
        "rules",
    }
    assert put_payload["name"] == "Protect main"
    assert put_payload["target"] == "branch"
    assert put_payload["enforcement"] == "active"
    assert put_payload["conditions"] == live["conditions"]
    assert put_payload["bypass_actors"] == live["bypass_actors"]

    put_rules = put_payload["rules"]
    assert [r["type"] for r in put_rules] == [
        "deletion",
        "non_fast_forward",
        "creation",
        "required_linear_history",
        "pull_request",
        "code_scanning",
        "required_status_checks",
    ]
    assert put_rules[:6] == live["rules"][:6]

    status_params = put_rules[6]["parameters"]
    assert status_params["strict_required_status_checks_policy"] is True
    assert status_params["do_not_enforce_on_create"] is False
    assert status_params["required_status_checks"] == [
        {"context": ctx, "integration_id": 15368} for ctx in CANONICAL_SEVEN_CHECKS
    ]


def test_reconciliation_plan_additive_keeps_existing_and_adds_missing_checks() -> None:
    contract = vbp.load_branch_protection_contract()
    live = _full_live_ruleset_payload(CONSOLIDATED_TWO_CHECKS)

    plan = vbp.build_ruleset_reconciliation_plan(contract, live, mode="additive")

    expected_planned = (*CONSOLIDATED_TWO_CHECKS, *MISSING_SIX_FROM_CONSOLIDATED)
    assert plan.additions == MISSING_SIX_FROM_CONSOLIDATED
    assert plan.removals == ()
    assert plan.planned == expected_planned
    status_rule = next(r for r in plan.payload["rules"] if r["type"] == "required_status_checks")
    assert status_rule["parameters"]["required_status_checks"] == [
        {"context": ctx, "integration_id": 15368} for ctx in expected_planned
    ]


def test_reconciliation_plan_refuses_inactive_enforcement_missing_rule_or_wrong_id() -> None:
    contract = vbp.load_branch_protection_contract()

    inactive = _full_live_ruleset_payload(CANONICAL_SEVEN_CHECKS, enforcement="evaluate")
    with pytest.raises(ValueError, match="expected enforcement 'active'"):
        vbp.build_ruleset_reconciliation_plan(contract, inactive, mode="exact")

    no_status_rule = _full_live_ruleset_payload(
        CANONICAL_SEVEN_CHECKS, include_status_checks_rule=False
    )
    with pytest.raises(ValueError, match="does not contain a 'required_status_checks' rule"):
        vbp.build_ruleset_reconciliation_plan(contract, no_status_rule, mode="exact")

    wrong_id = _full_live_ruleset_payload(CANONICAL_SEVEN_CHECKS, ruleset_id=9999999)
    with pytest.raises(ValueError, match="expected ruleset id 5921443"):
        vbp.build_ruleset_reconciliation_plan(contract, wrong_id, mode="exact")

    duplicate_rules = _full_live_ruleset_payload(CANONICAL_SEVEN_CHECKS)
    duplicate_rules["rules"].append(
        {
            "type": "required_status_checks",
            "parameters": {"required_status_checks": []},
        }
    )
    with pytest.raises(ValueError, match="multiple 'required_status_checks' rules"):
        vbp.build_ruleset_reconciliation_plan(contract, duplicate_rules, mode="exact")


def _make_fake_urlopen(
    live_ruleset: dict[str, Any],
    recorded_requests: list[dict[str, Any]],
) -> Callable[[object, float], io.BytesIO]:
    """Create a urlopen mock that handles GET and PUT for ruleset tests."""

    class _FakeResponse(io.BytesIO):
        def __enter__(self) -> _FakeResponse:
            return self

        def __exit__(self, *args: object) -> None:
            return None

    def _fake_urlopen(req: object, timeout: float = 30.0) -> _FakeResponse:
        raw_data = getattr(req, "data", None)
        body = json.loads(raw_data.decode("utf-8")) if raw_data else None
        recorded_requests.append(
            {
                "method": getattr(req, "method", None),
                "url": getattr(req, "full_url", None),
                "headers": {k.lower(): v for k, v in dict(getattr(req, "headers", {})).items()},
                "body": body,
                "timeout": timeout,
            }
        )
        return _FakeResponse(json.dumps(live_ruleset).encode("utf-8"))

    return _fake_urlopen


def test_cli_dry_run_previews_diff_without_put(capsys: pytest.CaptureFixture[str]) -> None:
    live = _full_live_ruleset_payload(CONSOLIDATED_TWO_CHECKS)
    requests: list[dict[str, Any]] = []

    with patch(
        "scripts.verify_branch_protection.urllib.request.urlopen",
        side_effect=_make_fake_urlopen(live, requests),
    ):
        rc = vbp.main(["--dry-run"])

    assert rc == 0
    out = capsys.readouterr().out
    assert "DRY-RUN, mode=exact" in out
    assert "+ Workspace Quality & Security" in out
    assert "- CI Gate" in out
    assert "Dry-run only: no changes were sent to GitHub." in out
    assert [r["method"] for r in requests] == ["GET"]
    assert requests[0]["url"] == (
        "https://api.github.com/repos/fderuiter/imednet-toolkit/rulesets/5921443"
    )


def test_cli_cutover_additive_dry_run_and_apply_modes(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_test_token")  # pragma: allowlist secret
    live = _full_live_ruleset_payload(CONSOLIDATED_TWO_CHECKS)

    # 1. Additive dry-run: no PUT sent, no removals planned
    dry_requests: list[dict[str, Any]] = []
    with patch(
        "scripts.verify_branch_protection.urllib.request.urlopen",
        side_effect=_make_fake_urlopen(live, dry_requests),
    ):
        assert vbp.main(["--cutover-additive", "--dry-run"]) == 0
    dry_out = capsys.readouterr().out
    assert "DRY-RUN, mode=additive" in dry_out
    assert "+ Workspace Quality & Security" in dry_out
    assert "- CI Gate" not in dry_out
    assert [r["method"] for r in dry_requests] == ["GET"]

    # 2. Additive apply: GET then PUT adding missing canonical checks alongside existing checks
    additive_requests: list[dict[str, Any]] = []
    with patch(
        "scripts.verify_branch_protection.urllib.request.urlopen",
        side_effect=_make_fake_urlopen(live, additive_requests),
    ):
        assert vbp.main(["--cutover-additive"]) == 0
    capsys.readouterr()
    assert [r["method"] for r in additive_requests] == ["GET", "PUT"]
    put_req = additive_requests[1]
    assert put_req["headers"]["authorization"] == "Bearer ghp_test_token"
    put_body = put_req["body"]
    assert isinstance(put_body, dict)
    status_rule = next(r for r in put_body["rules"] if r["type"] == "required_status_checks")
    assert [c["context"] for c in status_rule["parameters"]["required_status_checks"]] == [
        *CONSOLIDATED_TWO_CHECKS,
        *MISSING_SIX_FROM_CONSOLIDATED,
    ]

    # 3. Exact apply: GET then PUT leaving only the 7 canonical checks
    exact_requests: list[dict[str, Any]] = []
    with patch(
        "scripts.verify_branch_protection.urllib.request.urlopen",
        side_effect=_make_fake_urlopen(live, exact_requests),
    ):
        assert vbp.main(["--apply"]) == 0
    exact_out = capsys.readouterr().out
    assert "Updated ruleset 5921443" in exact_out
    assert [r["method"] for r in exact_requests] == ["GET", "PUT"]
    exact_body = exact_requests[1]["body"]
    assert isinstance(exact_body, dict)
    exact_status = next(r for r in exact_body["rules"] if r["type"] == "required_status_checks")
    assert exact_status["parameters"]["required_status_checks"] == [
        {"context": ctx, "integration_id": 15368} for ctx in CANONICAL_SEVEN_CHECKS
    ]


def test_cli_apply_skips_put_when_already_in_parity(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_test_token")  # pragma: allowlist secret
    aligned = _full_live_ruleset_payload(CANONICAL_SEVEN_CHECKS)
    requests: list[dict[str, Any]] = []

    with patch(
        "scripts.verify_branch_protection.urllib.request.urlopen",
        side_effect=_make_fake_urlopen(aligned, requests),
    ):
        assert vbp.main(["--apply"]) == 0

    out = capsys.readouterr().out
    assert "No update required" in out
    assert [r["method"] for r in requests] == ["GET"]


def test_cli_reconciliation_refusal_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    snapshot = tmp_path / "ruleset.json"
    snapshot.write_text(
        json.dumps(_full_live_ruleset_payload(CANONICAL_SEVEN_CHECKS)),
        encoding="utf-8",
    )

    # Refuses mutation when --rules-json is supplied
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_test_token")  # pragma: allowlist secret
    with patch("scripts.verify_branch_protection.urllib.request.urlopen") as mock_open:
        assert vbp.main(["--rules-json", str(snapshot), "--apply"]) == 1
        assert "Refusing to mutate live GitHub ruleset when --rules-json is supplied." in (
            capsys.readouterr().err
        )
        assert vbp.main(["--rules-json", str(snapshot), "--cutover-additive"]) == 1
        assert "Refusing to mutate live GitHub ruleset when --rules-json is supplied." in (
            capsys.readouterr().err
        )
        mock_open.assert_not_called()

    # Refuses mutation when enforcement is not active
    inactive = _full_live_ruleset_payload(CANONICAL_SEVEN_CHECKS, enforcement="disabled")
    inactive_requests: list[dict[str, Any]] = []
    with patch(
        "scripts.verify_branch_protection.urllib.request.urlopen",
        side_effect=_make_fake_urlopen(inactive, inactive_requests),
    ):
        assert vbp.main(["--apply"]) == 1
    assert "expected enforcement 'active'" in capsys.readouterr().err
    assert [r["method"] for r in inactive_requests] == ["GET"]

    # Refuses mutation when required_status_checks rule is absent
    missing_rule = _full_live_ruleset_payload(
        CANONICAL_SEVEN_CHECKS, include_status_checks_rule=False
    )
    missing_requests: list[dict[str, Any]] = []
    with patch(
        "scripts.verify_branch_protection.urllib.request.urlopen",
        side_effect=_make_fake_urlopen(missing_rule, missing_requests),
    ):
        assert vbp.main(["--apply"]) == 1
    assert "does not contain a 'required_status_checks' rule" in capsys.readouterr().err
    assert [r["method"] for r in missing_requests] == ["GET"]

    # Refuses mutation when no token is configured
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    with patch("scripts.verify_branch_protection.urllib.request.urlopen") as mock_open:
        assert vbp.main(["--apply"]) == 1
        assert "requires GITHUB_TOKEN or GH_TOKEN" in capsys.readouterr().err
        mock_open.assert_not_called()

    # Rejects conflicting --apply and --cutover-additive flags
    with pytest.raises(SystemExit) as exc_info:
        vbp.main(["--apply", "--cutover-additive"])
    assert exc_info.value.code == 2
