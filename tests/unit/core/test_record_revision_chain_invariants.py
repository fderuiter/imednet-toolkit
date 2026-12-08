"""Unit tests for strict and partial-slice 21 CFR Part 11 RecordRevision chain invariants."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from imednet.models.record_revisions import (
    RecordRevision,
    is_valid_record_revision_chain,
    sort_record_revision_chain,
    validate_record_revision_chain,
)
from imednet.models.records import RecordStatus
from imednet.spi import models as spi_models
from imednet_workflows.data_extraction import DataExtractionWorkflow


def test_strict_and_partial_slice_record_revision_chain_invariants() -> None:
    """Verify strict initial revision == 1, irreversible deletion, and allow_partial=True slice validation."""
    r1 = RecordRevision(
        studyKey="STUDY_AUDIT",
        recordRevisionId=1,
        recordId=500,
        recordOid="REC-500",
        recordRevision=1,
        dataRevision=1,
        recordStatus="Record Incomplete",
        user="crc_user",
        deleted=False,
        dateCreated="2026-01-10T09:00:00Z",
    )
    r2 = RecordRevision(
        studyKey="STUDY_AUDIT",
        recordRevisionId=2,
        recordId=500,
        recordOid="REC-500",
        recordRevision=2,
        dataRevision=2,
        recordStatus="Record Complete",
        user="pi_user",
        deleted=False,
        dateCreated="2026-01-12T10:00:00Z",
    )
    r3_deleted = RecordRevision(
        studyKey="STUDY_AUDIT",
        recordRevisionId=3,
        recordId=500,
        recordOid="REC-500",
        recordRevision=3,
        dataRevision=2,
        recordStatus="Record Complete",
        user="crc_user",
        deleted=True,
        dateCreated="2026-01-15T11:00:00Z",
    )
    r4_still_deleted = RecordRevision(
        studyKey="STUDY_AUDIT",
        recordRevisionId=4,
        recordId=500,
        recordOid="REC-500",
        recordRevision=4,
        dataRevision=2,
        recordStatus="Locked",
        user="pi_user",
        deleted=True,
        dateCreated="2026-01-18T12:00:00Z",
    )
    r4_resurrected = RecordRevision(
        studyKey="STUDY_AUDIT",
        recordRevisionId=5,
        recordId=500,
        recordOid="REC-500",
        recordRevision=4,
        dataRevision=2,
        recordStatus="Record Complete",
        user="pi_user",
        deleted=False,
        dateCreated="2026-01-18T12:00:00Z",
    )

    # 1. Strict mode rejects chains not starting at record_revision == 1
    with pytest.raises(ValueError, match="Missing initial record_revision in chain: expected 1"):
        validate_record_revision_chain([r2, r3_deleted])
    assert is_valid_record_revision_chain([r2, r3_deleted]) is False

    # 2. Irreversible deletion: deleted=True -> deleted=True passes; deleted=True -> deleted=False fails
    assert len(validate_record_revision_chain([r1, r2, r3_deleted, r4_still_deleted])) == 4
    with pytest.raises(ValueError, match="Irreversible deletion violated"):
        validate_record_revision_chain([r1, r2, r3_deleted, r4_resurrected])
    assert is_valid_record_revision_chain([r1, r2, r3_deleted, r4_resurrected]) is False
    assert r4_resurrected.can_follow(r3_deleted) is False
    assert r4_resurrected.can_follow(r3_deleted, allow_partial=True) is False
    assert r4_still_deleted.can_follow(r2, allow_partial=True) is True
    assert r4_still_deleted.can_follow(r2, allow_partial=False) is False

    # Irreversible deletion is also enforced in partial-slice mode
    with pytest.raises(ValueError, match="Irreversible deletion violated"):
        validate_record_revision_chain([r3_deleted, r4_resurrected], allow_partial=True)
    assert is_valid_record_revision_chain([r3_deleted, r4_resurrected], allow_partial=True) is False

    # 3. Actor-filtered slice from DataExtractionWorkflow.extract_audit_trail (revs 2 and 4)
    mock_sdk = MagicMock()
    mock_sdk.get_record_revisions.return_value = [r2, r4_still_deleted]
    workflow = DataExtractionWorkflow(mock_sdk)
    actor_slice = workflow.extract_audit_trail(
        "STUDY_AUDIT",
        start_date="2026-01-11",
        end_date="2026-01-20",
        user="pi_user",
        sort="recordRevision,asc",
    )
    assert [rev.record_revision for rev in actor_slice] == [2, 4]
    with pytest.raises(ValueError):
        RecordRevision.validate_chain(actor_slice)
    validated_slice = RecordRevision.validate_chain(actor_slice, allow_partial=True)
    assert [rev.record_revision for rev in validated_slice] == [2, 4]
    assert is_valid_record_revision_chain(actor_slice, allow_partial=True) is True

    # 4. Partial-slice mode still rejects out-of-order revisions, decreasing data_revision, and backdated timestamps
    with pytest.raises(ValueError, match="Non-monotonic record_revision"):
        RecordRevision.validate_chain([r4_still_deleted, r2], allow_partial=True)
    r5_regressed_data = RecordRevision(
        studyKey="STUDY_AUDIT",
        recordId=500,
        recordRevision=5,
        dataRevision=1,
        deleted=True,
        dateCreated="2026-01-20T12:00:00Z",
    )
    with pytest.raises(ValueError, match="Decreasing data_revision"):
        RecordRevision.validate_chain([r4_still_deleted, r5_regressed_data], allow_partial=True)
    r5_backdated = RecordRevision(
        studyKey="STUDY_AUDIT",
        recordId=500,
        recordRevision=5,
        dataRevision=2,
        deleted=True,
        dateCreated="2026-01-16T00:00:00Z",
    )
    with pytest.raises(ValueError, match="Backdated date_created"):
        RecordRevision.validate_chain([r4_still_deleted, r5_backdated], allow_partial=True)


def test_validate_follows_rejects_mm_dd_yyyy_backdating_data_jumps_and_status_deleted_resurrection() -> (
    None
):
    """Verify MM-DD-YYYY backdating, data_revision step bounds, RecordStatus.DELETED irreversibility, and non-mutating chain sort."""
    assert spi_models.sort_record_revision_chain is sort_record_revision_chain

    # 1. MM-DD-YYYY backdating vs chronological timestamps
    mdy_r1 = RecordRevision(
        studyKey="STUDY_AUDIT",
        recordId=610,
        recordOid=None,
        recordRevision=1,
        dataRevision=0,
        recordStatus="Record Incomplete",
        dateCreated="01-15-2026 14:30:00",
    )
    mdy_r2_backdated = RecordRevision(
        studyKey="STUDY_AUDIT",
        recordId=610,
        recordOid="REC-610",
        recordRevision=2,
        dataRevision=1,
        recordStatus="Record Complete",
        dateCreated="01-15-2026 12:00:00",
    )
    with pytest.raises(ValueError, match="Backdated date_created"):
        mdy_r2_backdated.validate_follows(mdy_r1)
    assert is_valid_record_revision_chain([mdy_r1, mdy_r2_backdated]) is False

    mdy_r2_valid = RecordRevision(
        studyKey="STUDY_AUDIT",
        recordId=610,
        recordOid="REC-610",
        recordRevision=2,
        dataRevision=1,
        recordStatus="Record Complete",
        dateCreated="01-15-2026 15:00:00",
    )
    assert mdy_r2_valid.validate_follows(mdy_r1) is True

    # 2. data_revision cannot advance faster than record_revision
    mdy_r2_jumped_data = RecordRevision(
        studyKey="STUDY_AUDIT",
        recordId=610,
        recordOid="REC-610",
        recordRevision=2,
        dataRevision=2,
        recordStatus="Record Complete",
        dateCreated="01-15-2026 15:00:00",
    )
    with pytest.raises(ValueError, match="Invalid data_revision jump"):
        mdy_r2_jumped_data.validate_follows(mdy_r1)
    assert mdy_r2_jumped_data.can_follow(mdy_r1) is False

    mdy_r4_jumped_partial = RecordRevision(
        studyKey="STUDY_AUDIT",
        recordId=610,
        recordOid="REC-610",
        recordRevision=4,
        dataRevision=4,
        recordStatus="Verified",
        dateCreated="01-17-2026 10:00:00",
    )
    with pytest.raises(ValueError, match="Invalid data_revision jump"):
        mdy_r4_jumped_partial.validate_follows(mdy_r1, allow_partial=True)

    # 3. RecordStatus.DELETED is irreversible across deleted=None and deleted=False payloads
    status_deleted_none = RecordRevision(
        studyKey="STUDY_AUDIT",
        recordId=610,
        recordOid="REC-610",
        recordRevision=3,
        dataRevision=1,
        recordStatus=RecordStatus.DELETED,
        deleted=None,
        dateCreated="01-16-2026 09:00:00",
    )
    status_deleted_false = RecordRevision(
        studyKey="STUDY_AUDIT",
        recordId=610,
        recordOid="REC-610",
        recordRevision=3,
        dataRevision=1,
        recordStatus="Deleted",
        deleted=False,
        dateCreated="01-16-2026 09:00:00",
    )
    status_still_deleted = RecordRevision(
        studyKey="STUDY_AUDIT",
        recordId=610,
        recordOid="REC-610",
        recordRevision=4,
        dataRevision=1,
        recordStatus="Deleted",
        deleted=False,
        dateCreated="01-16-2026 10:00:00",
    )
    status_resurrected = RecordRevision(
        studyKey="STUDY_AUDIT",
        recordId=610,
        recordOid="REC-610",
        recordRevision=4,
        dataRevision=1,
        recordStatus="Record Complete",
        deleted=False,
        dateCreated="01-16-2026 10:00:00",
    )
    assert status_still_deleted.validate_follows(status_deleted_false) is True
    for deleted_prev in (status_deleted_none, status_deleted_false):
        with pytest.raises(ValueError, match="Irreversible deletion violated"):
            status_resurrected.validate_follows(deleted_prev)
        with pytest.raises(ValueError, match="Irreversible deletion violated"):
            status_resurrected.validate_follows(deleted_prev, allow_partial=True)

    # 4. sort_record_revision_chain is non-mutating while direct validate_record_revision_chain rejects reversed input
    descending_input = [status_deleted_none, mdy_r2_valid, mdy_r1]
    original_snapshot = list(descending_input)
    with pytest.raises(ValueError):
        validate_record_revision_chain(descending_input)
    sorted_chain = sort_record_revision_chain(descending_input)
    assert descending_input == original_snapshot
    assert [rev.record_revision for rev in sorted_chain] == [1, 2, 3]
    assert len(validate_record_revision_chain(sorted_chain)) == 3

    heterogeneous = [
        {"studyKey": "S", "recordRevision": 2, "dataRevision": 1},
        {"studyKey": "S", "recordRevision": 1, "dataRevision": 1},
        {"studyKey": "S", "recordOid": "OID-A", "recordRevision": 2, "dataRevision": 2},
        {"studyKey": "S", "recordOid": "OID-A", "recordRevision": 1, "dataRevision": 1},
        {
            "studyKey": "S",
            "recordId": "STR-ID",
            "recordRevisionId": "REV-2",
            "recordRevision": 2,
            "dataRevision": 1,
        },
        {
            "studyKey": "S",
            "recordId": "STR-ID",
            "recordRevisionId": 1,
            "recordRevision": 1,
            "dataRevision": 1,
        },
    ]
    sorted_heterogeneous = sort_record_revision_chain(heterogeneous)
    assert len(validate_record_revision_chain(sorted_heterogeneous)) == 6
