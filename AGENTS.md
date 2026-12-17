# AGENTS.md — Contributor Guide

**Note:** Authoritative instructions for AI agents and human contributors working across **OpenAI Codex / ChatGPT**, **Claude Code**, and **Google Antigravity** in `imednet-toolkit`.

1. **Stack & Rules:** Follow dependencies, credential redaction, testing boundaries, and PR rules in `docs/reference/agent_rules.rst`.
2. **Verification:** Bootstrap with `uv sync --locked --all-packages --all-extras`, then run local CI gates per `docs/how-to/verification.rst` before opening PRs:
   - **Pre-commit:** `uvx pre-commit run --all-files` (single CI runner for formatting, Ruff linting, non-mutating `typos --force-exclude`, `detect-secrets`, root hygiene, and model-scoped `python -m imednet.models.engine --check`).
   - **Fast Hygiene Checks:** `uv run python scripts/run_fast_hygiene_checks.py` (runs `scripts/lint_readme.py`, `scripts/check_root_files.py`, `scripts/validate_release_notes.py`, the five fast `scripts.validate_docs` checks, and the `README.md` Quick Start snippet with `simulation_mode=True` in parity with both CI `fast-checks` jobs).
   - **Static & Coverage Gate:** `hatch run verify` (`verify-static` including `python -m imednet.models.engine --check`, `python -m imednet.models.engine --typecheck`, and `mypy`, plus `>=90%` coverage across all five packages).
   - **Strict Typing:** `uv run mypy packages examples tests/typing/endpoint_contracts.py` and `hatch run lint:mypy-check` enforce strict Python 3.12 typing across all 299 CI-checked files.
   - **CI Pipeline Graph:** In CI, `plan` schedules `quality`, `build`, `docs`, `fuzzing`, and `integration-sandbox` in parallel, then `test` shards with `IMEDNET_TEST_WHEELS=1` and `.venv/bin/pytest` when wheels are built, summarized by `ci-gate`.
   - **Documentation:** `hatch run docs`.
   - **Package Consumption:** `hatch run validate-package-consumption` (verifies wheels, sdist archives, clean-room sdist rebuilds, tightened internal `Requires-Dist` bounds via `python scripts/tighten_dependencies.py --verify-wheels <dir>`, `imednet.spi` AST lower-bound and published tag compatibility, `py.typed`, `mypy --strict`, and 21 extras when package sources change).
   - **Release Publishing & Preflight:** Automated publishing in `.github/workflows/release.yml` runs once from merged `chore: release main` commits via `python scripts/release_plan.py --base-ref HEAD~1 --head-ref HEAD` with manual `workflow_dispatch` recovery on `main` or release tags—pass `--wheel-dir <dir> --require-prebuilt` alongside `uvx --from "twine==7.0.0" twine check --strict <dir>/*` for local parity with `.github/workflows/release.yml`, or `--verify-release --package <pkg> --releasing-packages <json> --wheel-dir <dir>` for standalone release preflight checks.
   - **Quality & Security Audits:** `uvx hatch run quality:all` (runs across Python 3.12–3.14 using the active interpreter, enforcing a single strict `pylint --rcfile=pyproject.toml --disable=all --enable=duplicate-code` pass, isolating `semgrep` via `uvx`, and auditing 100% of external packages in `uv.lock` via `scripts/audit_dependencies.py` with zero ignored advisories).
   - **Performance Track:** When touching verification tracks, run `pytest tests/core/test_performance.py -m performance` (`--update-perf-baseline` to refresh `tests/core/baselines/performance_baseline.json`).
   - **Fuzzing Track:** When touching verification tracks, run `pytest tests/core/test_fuzz.py -m fuzzing` (`IMEDNET_FUZZ_RUNS=25000`, `IMEDNET_FUZZ_MAX_TOTAL_TIME=0`, and `IMEDNET_FUZZ_UNIT_TIMEOUT=10` defaults; set `IMEDNET_FUZZ_REPRODUCER=<path>` to replay a crash/timeout artifact locally).
   - **Verification Aggregation:** `python scripts/aggregate_verification.py --report-dir reports/verification --expect-track <track>` (exits `1` on missing tracks or `status == "failed"`).
3. **Architecture:** Adhere to package layering in `docs/explanation/architecture.rst` and `tests/unit/architecture/import_rules.py`.

## Cross-Harness Agent Skills Workflow

All canonical skills live under `.agents/skills/` (`.agents/skills/README.md`, registered in `.agents/skills.json`) using harness-agnostic action vocabulary and 1:1 `disable-model-invocation` ↔ `agents/openai.yaml` (`policy.allow_implicit_invocation`) parity.

- **Bootstrap:** Start by checking `.agents/skills/using-superpowers/SKILL.md` and your harness adapter (`using-superpowers/references/{codex,claude-code,antigravity}-tools.md`). For an interactive workflow map, see `/workflow-guide`.
- **Claude Code local setup:** Run `python scripts/setup_agent_harnesses.py` once per checkout to create gitignored `.claude/skills` and `@AGENTS.md` `CLAUDE.md` bridges (never commit symlinks since `core.symlinks` may be `false` on Windows).
- **Single-PR Flow:** `brainstorming` (+ `grilling` / `domain-modeling`) → `using-git-worktrees` → `writing-plans` → `subagent-driven-development` or `executing-plans` (+ `test-driven-development`) → `requesting-code-review` + `receiving-code-review` → `verification-before-completion` → `finishing-a-development-branch`.
- **Multi-PR Epics & Triage:** Use `to-spec`, `to-tickets`, `wayfinder`, and `triage` backed by `docs/agents/{issue-tracker,triage-labels}.md`.
- **Diagnostics & Utilities:** `systematic-debugging`, `improve-codebase-architecture` + `codebase-design`, `diagnosing-superpowers`, `writing-skills`, `research`, `prototype`, `resolving-merge-conflicts`, `wizard`, `handoff`, `wait-what`, `to-questionnaire`.

## Project Overrides & Governance Precedence

- **Environment Setup:** Use `uv sync --locked --all-packages --all-extras` (never `poetry`, unpinned `pip`, or unlisted deps). On Windows PowerShell, use `pwsh` with `scripts/env.ps1` / `.venv`, and prefer Git Bash (`C:\Program Files\Git\bin\bash.exe`) over WSL `bash.exe`.
- **Workspace & Root Hygiene:** Use native harness worktrees or `.worktrees/`; save ephemeral artifacts, questionnaires, and handoffs under `.scratch/` or OS temp, and emit verification reports and fuzzing corpora under gitignored `reports/verification/` and `.cache/verification/`—never repo root (`scripts/check_root_files.py`).
- **Specs & Domain Model:** Store single-PR specs/plans in `docs/superpowers/{specs,plans}/` (excluded in `docs/conf.py`). Maintain `CONTEXT.md` + `docs/adr/` via `domain-modeling` and regenerate `docs/adr/index.rst` via `hatch run docs` (`docs/agents/domain.md`).
- **Triage Label Precedence:** `docs/agents/triage-labels.md` is authoritative for live GitHub labels and overrides legacy label spellings in frozen `docs/reference/{issue_management,triage_playbook}.rst` and `.github/ISSUE_TEMPLATE/*.yml`.
- **PRs & Merging:** PR titles must satisfy Conventional Commits (`Semantic PR Title` CI check) and integrate via **Squash and merge** (`release-please`).
