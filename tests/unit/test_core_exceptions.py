"""Unit tests for core exceptions."""

from imednet import errors


def test_api_error_str_includes_details() -> None:
    """Test that api error str includes details."""
    err = errors.ApiError({"msg": "bad"}, status_code=400)
    text = str(err)
    assert "Status Code: 400" in text
    assert "msg" in text


def test_exception_hierarchy() -> None:
    """Test that exception hierarchy."""
    assert issubclass(errors.AuthenticationError, errors.ApiError)
    assert issubclass(errors.AuthorizationError, errors.ApiError)
    assert issubclass(errors.NotFoundError, errors.ApiError)
    assert issubclass(errors.RateLimitError, errors.ApiError)
    assert issubclass(errors.ServerError, errors.ApiError)
    assert issubclass(errors.ValidationError, errors.ApiError)

    # New check
    assert issubclass(errors.ClientError, errors.ImednetError)
    assert issubclass(errors.ValidationError, errors.ClientError)
    assert issubclass(errors.ValidationError, errors.ApiError)
    assert issubclass(errors.UnknownVariableTypeError, errors.ClientError)
    assert issubclass(errors.UnknownVariableTypeError, errors.ApiError)
    assert issubclass(errors.BadRequestError, errors.ValidationError)
    assert issubclass(errors.PathTraversalValidationError, errors.ClientError)
    assert issubclass(errors.OrchestratorError, errors.ImednetError)
    assert issubclass(errors.FilterConflictError, errors.OrchestratorError)
    assert issubclass(errors.OriginMismatchError, errors.OrchestratorError)


def test_filter_conflict_error_keeps_conflicting_filters() -> None:
    """Test that filter conflict error keeps conflicting filters."""
    whitelist = {"STUDY-A"}
    blacklist = {"STUDY-B"}

    err = errors.FilterConflictError(whitelist=whitelist, blacklist=blacklist)

    assert err.whitelist == whitelist
    assert err.blacklist == blacklist
    assert "mutually exclusive" in str(err)


def test_origin_mismatch_error_exports_and_attributes() -> None:
    """Test OriginMismatchError attributes, message formatting, and top-level export."""
    from imednet import OriginMismatchError as TopLevelOriginMismatchError

    assert TopLevelOriginMismatchError is errors.OriginMismatchError

    err = errors.OriginMismatchError(
        study_key="STUDY-001",
        profile="sponsor_a",
        target_base_url="https://wrong.example.com",
        sdk_base_url="https://a.imednetapi.com",
    )
    assert err.study_key == "STUDY-001"
    assert err.profile == "sponsor_a"
    assert err.target_base_url == "https://wrong.example.com"
    assert err.sdk_base_url == "https://a.imednetapi.com"
    assert str(err) == (
        "Origin mismatch for study target 'sponsor_a:STUDY-001': "
        "target base_url 'https://wrong.example.com' does not match resolved SDK "
        "base_url 'https://a.imednetapi.com'."
    )

    unprofiled_err = errors.OriginMismatchError(
        study_key="STUDY-002",
        target_base_url="https://wrong.example.com",
        sdk_base_url="https://a.imednetapi.com",
    )
    assert unprofiled_err.profile is None
    assert str(unprofiled_err) == (
        "Origin mismatch for study target 'STUDY-002': "
        "target base_url 'https://wrong.example.com' does not match resolved SDK "
        "base_url 'https://a.imednetapi.com'."
    )
