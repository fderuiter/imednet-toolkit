#!/usr/bin/env python3
"""Verify and optionally reconcile GitHub branch-protection required status checks.

By default this script is strictly read-only (HTTP GET only). Opt-in
reconciliation flags (``--dry-run``, ``--cutover-additive``, ``--apply``)
allow maintainers to preview and apply changes to the live ruleset while
preserving all non-status-check rules and metadata.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG_PATH = ROOT / ".github" / "required-status-checks.json"
DEFAULT_API_BASE_URL = "https://api.github.com"
DEFAULT_REPO = "fderuiter/imednet-toolkit"
USER_AGENT = "imednet-toolkit-branch-protection-drift"
GITHUB_ACTIONS_INTEGRATION_ID = 15368
_RULESET_PUT_FIELDS: tuple[str, ...] = (
    "name",
    "target",
    "enforcement",
    "conditions",
    "bypass_actors",
    "rules",
)
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


@dataclass(frozen=True)
class DeclaredRequiredCheck:
    """Canonical required status check entry declared in the repository."""

    context: str
    workflow: str
    job_id: str


@dataclass(frozen=True)
class BranchProtectionContract:
    """Repository-tracked branch protection contract for the default branch."""

    branch: str
    ruleset_id: int
    ruleset_name: str
    required_status_checks: tuple[DeclaredRequiredCheck, ...]

    @property
    def contexts(self) -> tuple[str, ...]:
        """Return the ordered tuple of canonical required status check contexts."""
        return tuple(item.context for item in self.required_status_checks)


@dataclass(frozen=True)
class DriftReport:
    """Comparison result between declared canonical checks and active GitHub rules."""

    expected: tuple[str, ...]
    actual: tuple[str, ...]
    missing: tuple[str, ...]
    extra: tuple[str, ...]
    errors: tuple[str, ...]

    @property
    def ok(self) -> bool:
        """Return True when no errors or missing required checks were detected."""
        return not self.missing and not self.errors


@dataclass(frozen=True)
class ReconciliationPlan:
    """Planned required-status-check reconciliation for a live GitHub ruleset."""

    mode: Literal["exact", "additive"]
    ruleset_id: int
    ruleset_name: str
    current: tuple[str, ...]
    planned: tuple[str, ...]
    additions: tuple[str, ...]
    removals: tuple[str, ...]
    payload: dict[str, Any]

    @property
    def has_changes(self) -> bool:
        """Return True when the reconciliation plan adds or removes any checks."""
        return bool(self.additions or self.removals)


def load_branch_protection_contract(
    config_path: Path = DEFAULT_CONFIG_PATH,
) -> BranchProtectionContract:
    """Load and validate the canonical required status checks contract.

    Args:
        config_path: Path to the canonical required-status-checks JSON file.

    Returns:
        A validated BranchProtectionContract instance.

    Raises:
        ValueError: If the configuration file is malformed or missing required fields.
    """
    raw = json.loads(config_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Expected JSON object in {config_path}")

    branch = raw.get("branch")
    if not isinstance(branch, str) or not branch.strip():
        raise ValueError(f"Missing non-empty 'branch' in {config_path}")

    ruleset_id = raw.get("ruleset_id")
    if not isinstance(ruleset_id, int) or isinstance(ruleset_id, bool) or ruleset_id <= 0:
        raise ValueError(f"Missing positive integer 'ruleset_id' in {config_path}")

    ruleset_name = raw.get("ruleset_name")
    if not isinstance(ruleset_name, str) or not ruleset_name.strip():
        raise ValueError(f"Missing non-empty 'ruleset_name' in {config_path}")

    entries = raw.get("required_status_checks")
    if not isinstance(entries, list) or not entries:
        raise ValueError(f"Expected non-empty 'required_status_checks' list in {config_path}")

    checks: list[DeclaredRequiredCheck] = []
    seen_contexts: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError(f"Invalid check entry in {config_path}: {entry!r}")
        context = entry.get("context")
        workflow = entry.get("workflow")
        job_id = entry.get("job_id")
        if (
            not isinstance(context, str)
            or not context.strip()
            or not isinstance(workflow, str)
            or not workflow.strip()
            or not isinstance(job_id, str)
            or not job_id.strip()
        ):
            raise ValueError(f"Incomplete check entry in {config_path}: {entry!r}")
        cleaned_context = context.strip()
        if cleaned_context in seen_contexts:
            raise ValueError(f"Duplicate check context {cleaned_context!r} in {config_path}")
        seen_contexts.add(cleaned_context)
        checks.append(
            DeclaredRequiredCheck(
                context=cleaned_context,
                workflow=workflow.strip(),
                job_id=job_id.strip(),
            )
        )

    return BranchProtectionContract(
        branch=branch.strip(),
        ruleset_id=ruleset_id,
        ruleset_name=ruleset_name.strip(),
        required_status_checks=tuple(checks),
    )


def _validate_api_base_url(api_base_url: str) -> str:
    """Validate and normalize the GitHub API base URL."""
    cleaned = api_base_url.strip().rstrip("/")
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"GitHub API base URL must be an http(s) URL, got: {api_base_url!r}")
    return cleaned


def _validate_repo(repo: str) -> str:
    """Validate an owner/repo repository slug."""
    cleaned = repo.strip()
    if not _REPO_RE.match(cleaned):
        raise ValueError(f"Repository must be in 'owner/repo' format, got: {repo!r}")
    return cleaned


def build_rules_api_url(
    *,
    api_base_url: str,
    repo: str,
    branch: str,
    ruleset_id: int,
    source: str,
) -> str:
    """Build the read-only GitHub REST API URL for branch rules or a specific ruleset.

    Args:
        api_base_url: Base URL for the GitHub REST API.
        repo: Target repository in ``owner/repo`` format.
        branch: Target branch name (used when ``source == 'branch-rules'``).
        ruleset_id: Ruleset ID (used when ``source == 'ruleset'``).
        source: Either ``'branch-rules'`` or ``'ruleset'``.

    Returns:
        The validated read-only API URL.
    """
    base = _validate_api_base_url(api_base_url)
    validated_repo = _validate_repo(repo)
    if source == "branch-rules":
        encoded_branch = urllib.parse.quote(branch, safe="")
        return f"{base}/repos/{validated_repo}/rules/branches/{encoded_branch}"
    if source == "ruleset":
        return f"{base}/repos/{validated_repo}/rulesets/{ruleset_id}"
    raise ValueError(f"Unsupported source {source!r}; expected 'branch-rules' or 'ruleset'")


def _validate_api_url(url: str) -> str:
    """Validate that a GitHub API request URL uses http(s) with a network host."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"GitHub API URL must be an http(s) URL, got: {url!r}")
    return url


def fetch_github_rules_payload(
    url: str,
    *,
    token: str | None = None,
    timeout: float = 30.0,
) -> Any:
    """Perform a read-only HTTP GET request to fetch GitHub rules metadata.

    Args:
        url: Validated GitHub REST API URL.
        token: Optional GitHub token for authenticated read-only requests.
        timeout: Socket timeout in seconds.

    Returns:
        Parsed JSON payload (list for branch-rules, dict for a single ruleset).
    """
    _validate_api_url(url)

    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": USER_AGENT,
    }
    if token and token.strip():
        headers["Authorization"] = f"Bearer {token.strip()}"

    req = urllib.request.Request(  # noqa: S310  # Scheme validated as http(s) above
        url,
        headers=headers,
        method="GET",
    )
    # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected  # Scheme validated as http(s) above
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310  # Scheme validated as http(s) above
        return json.loads(resp.read().decode("utf-8"))


def update_github_ruleset(
    url: str,
    payload: Mapping[str, Any],
    *,
    token: str,
    timeout: float = 30.0,
) -> Any:
    """Perform an HTTP PUT request to update a GitHub repository ruleset.

    Args:
        url: Validated GitHub REST API ruleset URL.
        payload: Full ruleset JSON body preserving all non-status-check rules.
        token: GitHub token with repository administration write access.
        timeout: Socket timeout in seconds.

    Returns:
        Parsed JSON response from GitHub.

    Raises:
        ValueError: If the URL is invalid or the token is empty.
    """
    _validate_api_url(url)
    cleaned_token = token.strip()
    if not cleaned_token:
        raise ValueError(
            "Reconciling a live GitHub ruleset requires GITHUB_TOKEN or GH_TOKEN "
            "with repository administration write access."
        )

    headers = {
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": USER_AGENT,
        "Authorization": f"Bearer {cleaned_token}",
    }
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(  # noqa: S310  # Scheme validated as http(s) above
        url,
        data=body,
        headers=headers,
        method="PUT",
    )
    # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected  # Scheme validated as http(s) above
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310  # Scheme validated as http(s) above
        raw_body = resp.read().decode("utf-8")
        return json.loads(raw_body) if raw_body.strip() else {}


def _extract_contexts_from_rule(rule: Mapping[str, Any]) -> list[str]:
    """Extract required status check context strings from a single rule object."""
    if rule.get("type") != "required_status_checks":
        return []
    parameters = rule.get("parameters")
    if not isinstance(parameters, Mapping):
        return []
    raw_checks = parameters.get("required_status_checks")
    if not isinstance(raw_checks, list):
        return []
    contexts: list[str] = []
    for item in raw_checks:
        if isinstance(item, Mapping):
            context = item.get("context")
            if isinstance(context, str) and context.strip():
                contexts.append(context.strip())
    return contexts


def extract_active_required_contexts(
    payload: Any,
    *,
    ruleset_id: int | None = None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Extract active required status check contexts from a GitHub rules API payload.

    Supports both:
    - ``GET /repos/{owner}/{repo}/rules/branches/{branch}`` (a JSON list of active rules)
    - ``GET /repos/{owner}/{repo}/rulesets/{ruleset_id}`` (a JSON ruleset object)

    Args:
        payload: Parsed JSON payload from the GitHub API or a local snapshot file.
        ruleset_id: Optional expected ruleset ID to verify against the payload.

    Returns:
        A ``(contexts, errors)`` tuple where ``contexts`` contains deduplicated required
        status check names and ``errors`` lists any structural or enforcement issues.
    """
    errors: list[str] = []
    found_contexts: list[str] = []

    if isinstance(payload, Mapping):
        enforcement = payload.get("enforcement")
        if enforcement != "active":
            errors.append(f"Expected ruleset enforcement 'active', got {enforcement!r}.")
        payload_id = payload.get("id")
        if ruleset_id is not None and payload_id is not None and payload_id != ruleset_id:
            errors.append(f"Expected ruleset id {ruleset_id}, got {payload_id!r}.")
        rules = payload.get("rules")
        if not isinstance(rules, list):
            errors.append("Ruleset payload is missing a 'rules' list.")
            return (), tuple(errors)
        for rule in rules:
            if isinstance(rule, Mapping):
                found_contexts.extend(_extract_contexts_from_rule(rule))
    elif isinstance(payload, list):
        matching_rules: list[Mapping[str, Any]] = []
        saw_ruleset_ids = False
        for rule in payload:
            if not isinstance(rule, Mapping):
                continue
            if "ruleset_id" in rule:
                saw_ruleset_ids = True
            if ruleset_id is not None and "ruleset_id" in rule:
                if rule.get("ruleset_id") == ruleset_id:
                    matching_rules.append(rule)
            else:
                matching_rules.append(rule)

        if ruleset_id is not None and saw_ruleset_ids and not matching_rules:
            errors.append(f"Ruleset {ruleset_id} was not found among active branch rules.")

        for rule in matching_rules:
            found_contexts.extend(_extract_contexts_from_rule(rule))
    else:
        errors.append(f"Unsupported GitHub rules payload type: {type(payload).__name__}.")

    deduped = tuple(dict.fromkeys(found_contexts))
    return deduped, tuple(errors)


def compare_required_checks(
    contract: BranchProtectionContract,
    payload: Any,
    *,
    ruleset_id: int | None = None,
    exact: bool = False,
) -> DriftReport:
    """Compare active GitHub required status checks against the canonical contract.

    Args:
        contract: Repository-tracked branch protection contract.
        payload: Parsed JSON response from the GitHub rules API.
        ruleset_id: Expected ruleset ID (defaults to ``contract.ruleset_id`` when provided).
        exact: When True, fail if unexpected extra required status checks are present.

    Returns:
        A DriftReport detailing missing checks, extra checks, and errors.
    """
    actual, extract_errors = extract_active_required_contexts(payload, ruleset_id=ruleset_id)
    expected = contract.contexts
    actual_set = set(actual)
    expected_set = set(expected)

    missing = tuple(ctx for ctx in expected if ctx not in actual_set)
    extra = tuple(ctx for ctx in actual if ctx not in expected_set)

    errors = list(extract_errors)
    if exact and extra:
        errors.append("Unexpected extra required status checks configured: " + ", ".join(extra))

    return DriftReport(
        expected=expected,
        actual=actual,
        missing=missing,
        extra=extra,
        errors=tuple(errors),
    )


def _find_status_checks_rule_index(rules: Sequence[Any]) -> int:
    """Locate the single required_status_checks rule index in a ruleset's rules list."""
    indices = [
        idx
        for idx, rule in enumerate(rules)
        if isinstance(rule, Mapping) and rule.get("type") == "required_status_checks"
    ]
    if not indices:
        raise ValueError("Live ruleset payload does not contain a 'required_status_checks' rule.")
    if len(indices) > 1:
        raise ValueError(
            "Live ruleset payload contains multiple 'required_status_checks' rules; "
            "refusing ambiguous reconciliation."
        )
    return indices[0]


def _extract_existing_check_entries(
    raw_checks: Sequence[Any],
) -> tuple[list[str], dict[str, dict[str, Any]]]:
    """Extract ordered contexts and deep-copied check entries from a live rule."""
    ordered_contexts: list[str] = []
    entries_by_context: dict[str, dict[str, Any]] = {}
    for item in raw_checks:
        if not isinstance(item, Mapping):
            continue
        context = item.get("context")
        if not isinstance(context, str) or not context.strip():
            continue
        cleaned = context.strip()
        if cleaned not in entries_by_context:
            ordered_contexts.append(cleaned)
            entry = copy.deepcopy(dict(item))
            entry["context"] = cleaned
            entries_by_context[cleaned] = entry
    return ordered_contexts, entries_by_context


def _compute_target_checks(
    *,
    contract_contexts: tuple[str, ...],
    current_contexts: list[str],
    entries_by_context: dict[str, dict[str, Any]],
    mode: Literal["exact", "additive"],
    default_integration_id: int,
) -> tuple[list[dict[str, Any]], tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """Compute target required_status_checks list and planned additions/removals."""
    current_set = set(current_contexts)
    contract_set = set(contract_contexts)

    if mode == "additive":
        planned_contexts = list(current_contexts)
        for ctx in contract_contexts:
            if ctx not in current_set:
                planned_contexts.append(ctx)
        additions = tuple(ctx for ctx in contract_contexts if ctx not in current_set)
        removals: tuple[str, ...] = ()
    else:
        planned_contexts = list(contract_contexts)
        additions = tuple(ctx for ctx in contract_contexts if ctx not in current_set)
        removals = tuple(ctx for ctx in current_contexts if ctx not in contract_set)

    target_entries: list[dict[str, Any]] = []
    for ctx in planned_contexts:
        if ctx in entries_by_context:
            target_entries.append(copy.deepcopy(entries_by_context[ctx]))
        else:
            target_entries.append(
                {
                    "context": ctx,
                    "integration_id": default_integration_id,
                }
            )
    return target_entries, tuple(planned_contexts), additions, removals


def build_ruleset_reconciliation_plan(
    contract: BranchProtectionContract,
    live_ruleset: Any,
    *,
    mode: Literal["exact", "additive"] = "exact",
    expected_ruleset_id: int | None = None,
    default_integration_id: int = GITHUB_ACTIONS_INTEGRATION_ID,
) -> ReconciliationPlan:
    """Build a safe PUT payload and diff plan from a live GitHub ruleset object.

    Preserves all non-status-check rules, ``conditions``, ``bypass_actors``,
    ``enforcement``, ``strict_required_status_checks_policy``,
    ``do_not_enforce_on_create``, and existing check ``integration_id`` values.

    Args:
        contract: Canonical repository branch-protection contract.
        live_ruleset: Parsed JSON response from
            ``GET /repos/{owner}/{repo}/rulesets/{ruleset_id}``.
        mode: ``'exact'`` for exact parity with the contract or ``'additive'``
            to append missing contract checks alongside existing checks.
        expected_ruleset_id: Expected ruleset ID to verify against the payload.
        default_integration_id: Integration ID assigned to newly added checks
            (defaults to ``15368`` for GitHub Actions).

    Returns:
        A ReconciliationPlan with the planned diff and full PUT payload.

    Raises:
        ValueError: If the live ruleset fails safety guards (non-active
            enforcement, mismatched ID, or missing required_status_checks rule).
    """
    if not isinstance(live_ruleset, Mapping):
        raise ValueError(
            "Live ruleset payload must be a JSON object from "
            "GET /repos/{owner}/{repo}/rulesets/{ruleset_id}."
        )

    enforcement = live_ruleset.get("enforcement")
    if enforcement != "active":
        raise ValueError(
            f"Refusing to reconcile ruleset: expected enforcement 'active', got {enforcement!r}."
        )

    target_ruleset_id = contract.ruleset_id if expected_ruleset_id is None else expected_ruleset_id
    payload_id = live_ruleset.get("id")
    if payload_id is not None and payload_id != target_ruleset_id:
        raise ValueError(
            f"Refusing to reconcile ruleset: expected ruleset id {target_ruleset_id}, "
            f"got {payload_id!r}."
        )

    raw_rules = live_ruleset.get("rules")
    if not isinstance(raw_rules, list):
        raise ValueError("Live ruleset payload is missing a 'rules' list.")

    rule_index = _find_status_checks_rule_index(raw_rules)
    status_rule = raw_rules[rule_index]
    parameters = status_rule.get("parameters")
    if not isinstance(parameters, Mapping) or not isinstance(
        parameters.get("required_status_checks"), list
    ):
        raise ValueError(
            "Live 'required_status_checks' rule is missing a "
            "'parameters.required_status_checks' list."
        )

    current_contexts, entries_by_context = _extract_existing_check_entries(
        parameters["required_status_checks"]
    )
    target_entries, planned_contexts, additions, removals = _compute_target_checks(
        contract_contexts=contract.contexts,
        current_contexts=current_contexts,
        entries_by_context=entries_by_context,
        mode=mode,
        default_integration_id=default_integration_id,
    )

    updated_rules = copy.deepcopy(raw_rules)
    updated_rules[rule_index]["parameters"]["required_status_checks"] = target_entries

    put_payload: dict[str, Any] = {}
    for field in _RULESET_PUT_FIELDS:
        if field == "rules":
            put_payload["rules"] = updated_rules
        elif field in live_ruleset:
            put_payload[field] = copy.deepcopy(live_ruleset[field])

    ruleset_name = str(live_ruleset.get("name") or contract.ruleset_name)
    return ReconciliationPlan(
        mode=mode,
        ruleset_id=target_ruleset_id,
        ruleset_name=ruleset_name,
        current=tuple(current_contexts),
        planned=planned_contexts,
        additions=additions,
        removals=removals,
        payload=put_payload,
    )


def format_reconciliation_diff(
    plan: ReconciliationPlan,
    *,
    repo: str,
    dry_run: bool,
) -> str:
    """Format a human-readable summary of planned required_status_checks changes.

    Args:
        plan: Reconciliation plan computed from the live ruleset.
        repo: Target repository in ``owner/repo`` format.
        dry_run: True when running in non-mutating preview mode.

    Returns:
        Multi-line diff report describing current, planned, added, and removed checks.
    """
    header_mode = "DRY-RUN" if dry_run else "APPLY"
    lines = [
        f"Ruleset reconciliation ({header_mode}, mode={plan.mode}) for {repo} "
        f"(ruleset {plan.ruleset_id} / {plan.ruleset_name}):",
        f"  Current required checks: {', '.join(plan.current) or '<none>'}",
        f"  Planned required checks: {', '.join(plan.planned) or '<none>'}",
    ]
    if not plan.has_changes:
        lines.append("  Changes: none (ruleset already matches target required status checks).")
        return "\n".join(lines)

    lines.append("  Planned diff:")
    for ctx in plan.additions:
        lines.append(f"    + {ctx}")
    for ctx in plan.removals:
        lines.append(f"    - {ctx}")
    return "\n".join(lines)


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments for branch-protection verification and reconciliation."""
    parser = argparse.ArgumentParser(
        description=(
            "Read-only check comparing active GitHub branch-protection required status checks "
            "against .github/required-status-checks.json, with opt-in ruleset reconciliation."
        )
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help="Path to canonical required-status-checks.json.",
    )
    parser.add_argument(
        "--repo",
        default=os.environ.get("GITHUB_REPOSITORY", DEFAULT_REPO),
        help="GitHub repository in owner/repo format (defaults to GITHUB_REPOSITORY).",
    )
    parser.add_argument(
        "--branch",
        default=None,
        help="Branch name to inspect (defaults to branch in config).",
    )
    parser.add_argument(
        "--ruleset-id",
        type=int,
        default=None,
        help="Expected ruleset ID (defaults to ruleset_id in config; 0 disables ID filtering).",
    )
    parser.add_argument(
        "--source",
        choices=("branch-rules", "ruleset"),
        default="branch-rules",
        help="GitHub REST API endpoint family to query (read-only GET).",
    )
    parser.add_argument(
        "--api-base-url",
        default=os.environ.get("GITHUB_API_URL", DEFAULT_API_BASE_URL),
        help="GitHub REST API base URL.",
    )
    parser.add_argument(
        "--rules-json",
        type=Path,
        default=None,
        help="Optional local JSON snapshot file to validate offline instead of calling GitHub.",
    )
    parser.add_argument(
        "--exact",
        action="store_true",
        help="Fail when extra non-canonical required status checks are also configured.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "Preview planned required_status_checks additions/removals without mutating "
            "GitHub (defaults to exact parity; combine with --cutover-additive to preview "
            "additive cutover)."
        ),
    )
    reconcile_group = parser.add_mutually_exclusive_group()
    reconcile_group.add_argument(
        "--cutover-additive",
        action="store_true",
        help=(
            "Add missing canonical required status checks alongside existing checks "
            "for zero-gap cutover (combine with --dry-run to preview without PUT)."
        ),
    )
    reconcile_group.add_argument(
        "--apply",
        action="store_true",
        help=(
            "Reconcile the live ruleset to exact parity with .github/required-status-checks.json "
            "(combine with --dry-run to preview without PUT)."
        ),
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=30.0,
        help="HTTP request timeout in seconds.",
    )
    return parser.parse_args(argv)


def _run_reconciliation(
    args: argparse.Namespace,
    contract: BranchProtectionContract,
    *,
    ruleset_id: int | None,
) -> int:
    """Execute opt-in ruleset reconciliation (dry-run preview or live PUT)."""
    dry_run: bool = args.dry_run or not (args.apply or args.cutover_additive)
    mode: Literal["exact", "additive"] = "additive" if args.cutover_additive else "exact"

    if ruleset_id is None or ruleset_id <= 0:
        raise ValueError("Ruleset reconciliation requires a positive --ruleset-id.")
    if args.rules_json is not None and not dry_run:
        raise ValueError("Refusing to mutate live GitHub ruleset when --rules-json is supplied.")

    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if not dry_run and (not token or not token.strip()):
        raise ValueError(
            "Reconciling a live GitHub ruleset requires GITHUB_TOKEN or GH_TOKEN "
            "with repository administration write access."
        )

    ruleset_url = build_rules_api_url(
        api_base_url=args.api_base_url,
        repo=args.repo,
        branch=args.branch or contract.branch,
        ruleset_id=ruleset_id,
        source="ruleset",
    )

    if args.rules_json is not None:
        live_ruleset = json.loads(args.rules_json.read_text(encoding="utf-8"))
    else:
        live_ruleset = fetch_github_rules_payload(
            ruleset_url,
            token=token,
            timeout=args.timeout,
        )

    plan = build_ruleset_reconciliation_plan(
        contract,
        live_ruleset,
        mode=mode,
        expected_ruleset_id=ruleset_id,
    )
    print(format_reconciliation_diff(plan, repo=args.repo, dry_run=dry_run))

    if dry_run:
        print("Dry-run only: no changes were sent to GitHub.")
        return 0

    if not plan.has_changes:
        print("No update required: live ruleset already matches target state.")
        return 0

    update_github_ruleset(
        ruleset_url,
        plan.payload,
        token=token or "",
        timeout=args.timeout,
    )
    print(
        f"Updated ruleset {plan.ruleset_id} ({plan.ruleset_name}) on {args.repo} "
        f"with mode={plan.mode}."
    )
    return 0


def _run_drift_check(
    args: argparse.Namespace,
    contract: BranchProtectionContract,
    *,
    branch: str,
    ruleset_id: int | None,
) -> int:
    """Execute the default read-only drift verification check."""
    if args.rules_json is not None:
        payload = json.loads(args.rules_json.read_text(encoding="utf-8"))
    else:
        url = build_rules_api_url(
            api_base_url=args.api_base_url,
            repo=args.repo,
            branch=branch,
            ruleset_id=contract.ruleset_id if ruleset_id is None else ruleset_id,
            source=args.source,
        )
        token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
        payload = fetch_github_rules_payload(url, token=token, timeout=args.timeout)

    report = compare_required_checks(
        contract,
        payload,
        ruleset_id=ruleset_id,
        exact=args.exact,
    )

    print(
        f"Branch protection check for {args.repo}@{branch} "
        f"(ruleset {contract.ruleset_id} / {contract.ruleset_name}):"
    )
    print(f"  Expected required checks: {', '.join(report.expected)}")
    print(f"  Active required checks:   {', '.join(report.actual) or '<none>'}")
    if report.extra:
        print(f"  Extra active checks:      {', '.join(report.extra)}")
    if report.missing:
        print(
            f"  Missing required checks:  {', '.join(report.missing)}",
            file=sys.stderr,
        )
    for err in report.errors:
        print(f"  Error: {err}", file=sys.stderr)

    if not report.ok:
        return 1

    print("Branch protection required status checks match the canonical contract.")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Run branch-protection verification or opt-in ruleset reconciliation."""
    args = _parse_args(argv)
    try:
        contract = load_branch_protection_contract(args.config)
        branch = args.branch or contract.branch
        ruleset_id: int | None
        if args.ruleset_id is None:
            ruleset_id = contract.ruleset_id
        elif args.ruleset_id == 0:
            ruleset_id = None
        else:
            ruleset_id = args.ruleset_id

        if args.dry_run or args.cutover_additive or args.apply:
            return _run_reconciliation(args, contract, ruleset_id=ruleset_id)
        return _run_drift_check(args, contract, branch=branch, ruleset_id=ruleset_id)
    except (OSError, ValueError, json.JSONDecodeError, urllib.error.URLError) as exc:
        print(f"Branch protection check failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
