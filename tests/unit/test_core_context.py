"""Unit tests for core context."""

import pytest

from imednet.core.context import (
    _UNSET_ARG,
    get_current_study,
    get_study_context,
    require_bound_argument,
    reset_study_context,
    resolve_study_key,
    set_study_context,
    study_context,
)
from imednet.errors.validation import ConfigurationError, PathTraversalValidationError


def test_set_and_reset_study_context() -> None:
    """Test that set and reset study context."""
    token = set_study_context("S1")
    assert get_current_study() == "S1"
    reset_study_context(token)
    with pytest.raises(ConfigurationError):
        get_current_study()


def test_study_context_manager_resets_to_none() -> None:
    """Test that study context manager resets to none."""
    with study_context("S1"):
        assert get_current_study() == "S1"
        assert get_study_context() == "S1"

    assert get_study_context() is None


def test_study_context_manager_restores_previous_context() -> None:
    """Test that study context manager restores previous context."""
    with study_context("OUTER"):
        with study_context("INNER"):
            assert get_current_study() == "INNER"
        assert get_current_study() == "OUTER"


def test_resolve_study_key_explicit_and_context_fallback() -> None:
    """Test resolve_study_key prefers explicit key and falls back to study_context."""
    assert resolve_study_key("EXPLICIT-STUDY") == "EXPLICIT-STUDY"
    with study_context("CTX-STUDY"):
        assert resolve_study_key(None) == "CTX-STUDY"
        assert resolve_study_key("OVERRIDE-STUDY") == "OVERRIDE-STUDY"


def test_resolve_study_key_missing_raises_configuration_error() -> None:
    """Test resolve_study_key raises ConfigurationError when missing and required."""
    with pytest.raises(ConfigurationError, match="study_context"):
        resolve_study_key(None)
    assert resolve_study_key(None, allow_missing=True) is None


def test_resolve_study_key_validates_context_resolved_segment() -> None:
    """Test resolve_study_key runs validate_path_segment on context-resolved keys."""
    with study_context("../escape"), pytest.raises(PathTraversalValidationError):
        resolve_study_key(None)
    with pytest.raises(PathTraversalValidationError):
        resolve_study_key("")


def test_resolve_study_key_exempts_non_study_scoped_endpoints() -> None:
    """Test requires_study_key=False never injects ambient study_context."""
    with study_context("AMBIENT-STUDY"):
        assert resolve_study_key(None, requires_study_key=False) is None
        assert resolve_study_key("EXPLICIT", requires_study_key=False) == "EXPLICIT"
        assert resolve_study_key(["S1", "S2"], requires_study_key=False) is None
        assert resolve_study_key([], requires_study_key=False) is None
        for invalid in ("", "   ", [""], ["S1", "../bad"]):
            with pytest.raises(PathTraversalValidationError):
                resolve_study_key(invalid, requires_study_key=False)


def test_require_bound_argument() -> None:
    """Test require_bound_argument rejects unset sentinel and returns bound values."""
    assert require_bound_argument("B1", name="batch_id", method="poll") == "B1"
    assert require_bound_argument(None, name="records_data", method="create") is None
    with pytest.raises(TypeError, match=r"poll\(\) missing 1 required argument: 'batch_id'"):
        require_bound_argument(_UNSET_ARG, name="batch_id", method="poll")
