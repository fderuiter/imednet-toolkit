"""Unit tests for sdk convenience async."""

import pytest

import imednet.sdk as sdk_mod


@pytest.mark.asyncio
async def test_async_convenience_methods_delegate_to_endpoints(monkeypatch) -> None:
    """Test that async convenience methods delegate to endpoints asynchronously."""
    sdk = sdk_mod.AsyncImednetSDK(
        api_key="key", security_key="secret", base_url="https://example.com"
    )
    calls = {}

    async def fake_studies_async_list(study_key=None, **kw):
        """Helper function to fake studies async list."""
        calls["studies"] = kw
        return ["STUDY"]

    async def fake_records_async_list(study_key, record_data_filter=None, **kw):
        """Helper function to fake records async list."""
        calls["records"] = (study_key, record_data_filter, kw)
        return ["REC"]

    async def fake_sites_async_list(study_key, **kw):
        """Helper function to fake sites async list."""
        calls["sites"] = (study_key, kw)
        return ["SITE"]

    async def fake_subjects_async_list(study_key, **kw):
        """Helper function to fake subjects async list."""
        calls["subjects"] = (study_key, kw)
        return ["SUB"]

    async def fake_forms_async_list(study_key, **kw):
        """Helper function to fake forms async list."""
        calls["forms"] = (study_key, kw)
        return ["FORM"]

    async def fake_intervals_async_list(study_key, **kw):
        """Helper function to fake intervals async list."""
        calls["intervals"] = (study_key, kw)
        return ["INT"]

    async def fake_variables_async_list(study_key, **kw):
        """Helper function to fake variables async list."""
        calls["variables"] = (study_key, kw)
        return ["VAR"]

    async def fake_visits_async_list(study_key, **kw):
        """Helper function to fake visits async list."""
        calls["visits"] = (study_key, kw)
        return ["VIS"]

    async def fake_codings_async_list(study_key, **kw):
        """Helper function to fake codings async list."""
        calls["codings"] = (study_key, kw)
        return ["COD"]

    async def fake_queries_async_list(study_key, **kw):
        """Helper function to fake queries async list."""
        calls["queries"] = (study_key, kw)
        return ["QUERY"]

    async def fake_record_revisions_async_list(study_key, **kw):
        """Helper function to fake record revisions async list."""
        calls["record_revisions"] = (study_key, kw)
        return ["REV"]

    async def fake_users_async_list(study_key, include_inactive=False):
        """Helper function to fake users async list."""
        calls["users"] = (study_key, include_inactive)
        return ["USER"]

    async def fake_async_get_job(study_key, batch_id):
        """Helper function to fake async get job."""
        calls["job"] = (study_key, batch_id)
        return "JOBOBJ"

    monkeypatch.setattr(sdk.studies, "list", fake_studies_async_list)
    monkeypatch.setattr(sdk.records, "list", fake_records_async_list)
    monkeypatch.setattr(sdk.sites, "list", fake_sites_async_list)
    monkeypatch.setattr(sdk.subjects, "list", fake_subjects_async_list)
    monkeypatch.setattr(sdk.forms, "list", fake_forms_async_list)
    monkeypatch.setattr(sdk.intervals, "list", fake_intervals_async_list)
    monkeypatch.setattr(sdk.variables, "list", fake_variables_async_list)
    monkeypatch.setattr(sdk.visits, "list", fake_visits_async_list)
    monkeypatch.setattr(sdk.codings, "list", fake_codings_async_list)
    monkeypatch.setattr(sdk.queries, "list", fake_queries_async_list)
    monkeypatch.setattr(sdk.record_revisions, "list", fake_record_revisions_async_list)
    monkeypatch.setattr(sdk.users, "list", fake_users_async_list)
    monkeypatch.setattr(sdk.jobs, "get", fake_async_get_job)

    assert await sdk.get_studies(status="active") == ["STUDY"]
    assert await sdk.get_records("S1", record_data_filter="x") == ["REC"]
    assert await sdk.get_sites("S1", country="US") == ["SITE"]
    assert await sdk.get_subjects("S1", status="new") == ["SUB"]
    assert await sdk.get_forms("S1", page=2) == ["FORM"]
    assert await sdk.get_intervals("S1") == ["INT"]
    assert await sdk.get_variables("S1") == ["VAR"]
    assert await sdk.get_visits("S1") == ["VIS"]
    assert await sdk.get_codings("S1") == ["COD"]
    assert await sdk.get_queries("S1", status="open") == ["QUERY"]
    assert await sdk.get_record_revisions("S1") == ["REV"]
    assert await sdk.get_users("S1", include_inactive=True) == ["USER"]
    assert await sdk.get_job("S1", "B1") == "JOBOBJ"

    assert calls["studies"] == {"status": "active"}
    assert calls["records"] == ("S1", "x", {})
    assert calls["sites"] == ("S1", {"country": "US"})
    assert calls["subjects"] == ("S1", {"status": "new"})
    assert calls["forms"] == ("S1", {"page": 2})
    assert calls["intervals"] == ("S1", {})
    assert calls["variables"] == ("S1", {})
    assert calls["visits"] == ("S1", {})
    assert calls["codings"] == ("S1", {})
    assert calls["queries"] == ("S1", {"status": "open"})
    assert calls["record_revisions"] == ("S1", {})
    assert calls["users"] == ("S1", True)
    assert calls["job"] == ("S1", "B1")


@pytest.mark.asyncio
async def test_async_poll_job_convenience(monkeypatch) -> None:
    """Test that async poll job convenience asynchronously."""
    sdk = sdk_mod.AsyncImednetSDK(
        api_key="key", security_key="secret", base_url="https://example.com"
    )
    calls = {}

    class FakePoller:
        """Test suite for FakePoller."""

        def __init__(self, get_func, **kwargs):
            """Initialize the test object."""
            calls["init"] = get_func

        async def run(self, study_key, batch_id, interval, timeout):
            """Helper function to run."""
            calls["run"] = (study_key, batch_id, interval, timeout)
            return "JOBOBJ"

    monkeypatch.setattr("imednet.utils.job_poller.AsyncJobPoller", FakePoller)

    assert await sdk.poll_job("S1", "B1", interval=10, timeout=100) == "JOBOBJ"
    assert calls["run"] == ("S1", "B1", 10, 100)
