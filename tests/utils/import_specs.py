"""Stand-in for ``importlib.util.find_spec`` that reports every module as installed."""

from importlib.machinery import ModuleSpec


def fake_spec(name: str, package: str | None = None) -> ModuleSpec:  # noqa: ARG001
    """Return a real, empty spec. coverage.py also calls find_spec and reads ``spec.origin``."""
    return ModuleSpec(name, None)
