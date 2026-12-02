"""Unit tests for utils schema async."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from imednet.errors import ValidationError
from imednet.models.forms import Form
from imednet.models.variables import Variable
from imednet.validation.cache import AsyncSchemaValidator


def _make_var(name: str, form_id: int = 1, form_key: str = "F1") -> Variable:
    """Helper function to  make var."""
    return Variable(variable_name=name, variable_type="integer", form_id=form_id, form_key=form_key)


@pytest.mark.asyncio
async def test_async_schema_cache_refresh() -> None:
    """Test that async schema cache refresh asynchronously."""
    forms = MagicMock()
    forms.list.return_value = [Form(form_id=1, form_key="F1")]
    variables = MagicMock()
    var = _make_var("age")

    async def mock_async_list(*args, **kwargs):
        """Helper function to mock async list."""
        yield var

    variables.list = MagicMock(side_effect=mock_async_list)

    sdk = MagicMock()
    sdk.forms = forms
    sdk.variables = variables
    validator = AsyncSchemaValidator(sdk)

    await validator.schema.refresh(forms, variables, study_key="ST")

    assert validator.schema.form_key_from_id(1) == "F1"
    assert validator.schema.variables_for_form("F1")["age"] is var
    variables.list.assert_called_once_with(study_key="ST")


@pytest.mark.asyncio
async def test_validate_record_and_batch_async() -> None:
    """Test that validate record and batch async asynchronously."""
    var = _make_var("age")
    sdk = MagicMock()
    sdk.get_variables = AsyncMock(return_value=[var])
    validator = AsyncSchemaValidator(sdk)

    record = {"formKey": "F1", "data": {"age": 1}}
    await validator.validate_record("ST", record)
    sdk.get_variables.assert_awaited_once_with(study_key="ST")

    validator.validate_record = AsyncMock()  # type: ignore[assignment]
    await validator.validate_batch("ST", [record, record])
    assert validator.validate_record.await_count == 2


@pytest.mark.asyncio
async def test_unknown_form_refreshes_and_raises() -> None:
    """Test that unknown form refreshes and raises asynchronously."""
    var = _make_var("age")
    sdk = MagicMock()
    sdk.get_variables = AsyncMock(return_value=[var])
    validator = AsyncSchemaValidator(sdk)

    with pytest.raises(ValidationError, match="Unknown form BAD"):
        await validator.validate_record("ST", {"formKey": "BAD", "data": {}})
    sdk.get_variables.assert_awaited_once_with(study_key="ST")
