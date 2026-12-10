# Changelog

All distributions in the `imednet-toolkit` workspace follow independent Semantic Versioning managed by Release Please. Release history, breaking changes, and migration notes are maintained in each package's `CHANGELOG.md` and published on [GitHub Releases](https://github.com/fderuiter/imednet-toolkit/releases):

| Distribution | Workspace Directory | Package Changelog |
| :--- | :--- | :--- |
| `imednet` | `packages/core` | [`packages/core/CHANGELOG.md`](packages/core/CHANGELOG.md) |
| `imednet-workflows` | `packages/plugins-workflows` | [`packages/plugins-workflows/CHANGELOG.md`](packages/plugins-workflows/CHANGELOG.md) |
| `imednet-plugins-sinks` | `packages/plugins-sinks` | [`packages/plugins-sinks/CHANGELOG.md`](packages/plugins-sinks/CHANGELOG.md) |
| `apache-airflow-providers-imednet` | `packages/providers-airflow` | [`packages/providers-airflow/CHANGELOG.md`](packages/providers-airflow/CHANGELOG.md) |
| `imednet-tui` | `packages/plugins-tui` | [`packages/plugins-tui/CHANGELOG.md`](packages/plugins-tui/CHANGELOG.md) |

## Compatibility & Release Policy

See [`docs/reference/compatibility.rst`](docs/reference/compatibility.rst) for supported Python versions, dependency bounds, public API stability contracts, and deprecation policies across workspace distributions.

### Breaking Support Policy Notice

CPython 3.11 support has been dropped across all five distributions and workspace checkouts. All packages now declare `requires-python = ">=3.12,<3.15"` (CPython 3.12, 3.13, and 3.14). Recreate any Python 3.11 or older virtual environments with a supported interpreter before upgrading.
