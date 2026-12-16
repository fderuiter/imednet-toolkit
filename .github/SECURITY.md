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

- Open a private vulnerability report in the repository Security tab (`Security -> Advisories -> Report a vulnerability`) with reproduction steps, affected package(s), and impact details.

We acknowledge reports within 48 hours and coordinate a fix and disclosure timeline with the reporter once the issue is confirmed.

## Automated Security Scanning

- **GitHub CodeQL Default Setup:** Code scanning for Python, JavaScript/TypeScript, and GitHub Actions is actively managed by GitHub CodeQL Default Setup (`dynamic/github-code-scanning/codeql`) on `main` and pull requests. Do not add a custom `.github/workflows/codeql.yml` workflow or invoke `github/codeql-action/init` or `github/codeql-action/analyze` while Default Setup is enabled; disable CodeQL Default Setup in repository settings before migrating to a custom CodeQL workflow.
- **Pull Request Dependency Review:** Pull requests run the `Dependency Review` job (`actions/dependency-review-action`) in `.github/workflows/ci.yml` to block moderate-or-higher dependency vulnerabilities and denied copyleft licenses (`GPL-2.0`, `GPL-3.0`, `AGPL-3.0`, `LGPL-2.1`, `LGPL-3.0`) before merge.
