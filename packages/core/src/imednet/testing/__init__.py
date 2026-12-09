# pylint: disable=duplicate-code
"""Test utilities for the iMedNet SDK.

.. warning::

   This package provides helpers for writing tests against the SDK.
   Its interface is **unstable** and may change between minor releases.
   Do not rely on it in production code.

"""

from .fake_data import (
    fake_coding,
    fake_form,
    fake_forms_for_cache,
    fake_interval,
    fake_job,
    fake_query,
    fake_record,
    fake_record_revision,
    fake_site,
    fake_study,
    fake_subject,
    fake_user,
    fake_variable,
    fake_variables_for_cache,
    fake_visit,
)
from .typed_values import canonical_type, value_for

__all__ = [
    "canonical_type",
    "fake_coding",
    "fake_form",
    "fake_forms_for_cache",
    "fake_interval",
    "fake_job",
    "fake_query",
    "fake_record",
    "fake_record_revision",
    "fake_site",
    "fake_study",
    "fake_subject",
    "fake_user",
    "fake_variable",
    "fake_variables_for_cache",
    "fake_visit",
    "value_for",
]
