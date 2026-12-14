## Migration Notes (v1.x to v2.0.0)

* **CPython 3.12+ required (`>=3.12,<3.15`):** CPython 3.11 support has been removed across all five distributions and workspace checkouts. Recreate any Python 3.11 or older virtual environments with CPython 3.12, 3.13, or 3.14 before upgrading (for workspace checkouts, run `uv sync --locked --all-packages --all-extras`).
* **`study_context` replaces removed `ctx` parameter:** The deprecated `ctx` constructor parameter has been removed from `GenericEndpoint` and derived base endpoints (passing `ctx` raises `TypeError`). Use `sdk.study_context(study_key)` for scoped study selection (context tokens are restored on exit), and migrate historical three-positional generic constructors to explicit keyword arguments.
