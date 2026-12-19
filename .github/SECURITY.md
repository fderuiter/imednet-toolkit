# Security Policy

## Supported Versions

Only the latest release of each workspace package (`imednet`, `imednet-workflows`, `imednet-plugins-sinks`, `imednet-tui`, and `apache-airflow-providers-imednet`) receives security updates under the single-branch development model.

| Version | Supported |
| --- | --- |
| Latest release on `main` | Yes |
| Older releases | No |

## Reporting a Vulnerability

Do not open a public GitHub issue or pull request for security vulnerabilities.

This repository is an unofficial, community-maintained toolkit. Report vulnerabilities privately to the repository maintainers exclusively through **GitHub Security Advisories**:

- Open a private vulnerability report using [GitHub Security Advisories](https://github.com/fderuiter/imednet-toolkit/security/advisories/new) (or via the repository Security tab: `Security -> Advisories -> Report a vulnerability`) with reproduction steps, affected package(s), and impact details.

We acknowledge reports within 48 hours and coordinate a fix and disclosure timeline with the reporter once the issue is confirmed.

## Automated Security Scanning

- **GitHub CodeQL Advanced Setup:** Code scanning for Python, JavaScript/TypeScript, and GitHub Actions is managed by `.github/workflows/codeql.yml` on `main` pushes, pull requests (with PR-number concurrency cancellation and zero-runner closed-PR cancellation), and a weekly schedule. Keep GitHub CodeQL Default Setup disabled in repository Code Security settings (`Settings -> Code security -> CodeQL analysis`) so SARIF uploads do not collide. Maintainers can verify that Default Setup stays disabled via `GET /repos/fderuiter/imednet-toolkit/code-scanning/default-setup` (expecting `{"state": "not-configured"}`; disable with `PATCH` if active), cancel any remaining queued runs in the Default Setup workflow (`dynamic/github-code-scanning/codeql`), and confirm a fresh `.github/workflows/codeql.yml` run on `main` uploads SARIF results cleanly for all configured languages.
- **Pull Request Dependency Review:** Pull requests run the `Dependency Review` job (`actions/dependency-review-action`) in `.github/workflows/ci.yml` to block moderate-or-higher dependency vulnerabilities and denied copyleft licenses (`GPL-2.0`, `GPL-3.0`, `AGPL-3.0`, `LGPL-2.1`, `LGPL-3.0`) before merge, with license-only exemptions (`allow-dependencies-licenses`) strictly scoped to dev/CI-only static analysis tools (`pkg:pypi/pylint`, `pkg:pypi/astroid`, `pkg:pypi/semgrep`) that are never distributed in runtime wheels.
