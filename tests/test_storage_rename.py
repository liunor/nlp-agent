from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from server.storage.service import StorageService


@pytest.mark.asyncio
async def test_rename_refreshes_server_generated_fields_before_serialization():
    item = SimpleNamespace(id="file", parent_id=None, display_name="old.txt", updated_at="old")

    async def flush():
        item.updated_at = None  # AsyncSession expires server-onupdate columns.

    async def refresh(value):
        value.updated_at = "new"

    service = object.__new__(StorageService)
    service.db = SimpleNamespace(flush=AsyncMock(side_effect=flush), refresh=AsyncMock(side_effect=refresh))
    service.get_file = AsyncMock(return_value=item)
    service._sibling_named = AsyncMock(return_value=None)

    def serialize(value):
        assert value.updated_at is not None
        return {"name": value.display_name, "updated_at": value.updated_at}

    service.serialize = serialize
    assert await service.rename("file", "new.txt") == {"name": "new.txt", "updated_at": "new"}
