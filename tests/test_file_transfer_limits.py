from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from core.identity import AuthenticatedPrincipal
from server.storage.transfer_service import FileTransferService
from server.storage.service import StorageValidationError


def service():
    db = AsyncMock()
    svc = FileTransferService(db, AuthenticatedPrincipal(user_id="sender", workspace_ids=frozenset({"w"})))
    return svc, db


@pytest.mark.asyncio
@pytest.mark.parametrize("counts", [[10], [0, 100], [0, 0, 50], [0, 0, 0, 10]])
async def test_send_limits_reject_before_copy(counts):
    svc, db = service()
    db.scalar.side_effect = counts
    with pytest.raises(StorageValidationError):
        await svc._enforce_send_limits("receiver")


@pytest.mark.asyncio
async def test_send_limits_allow_below_thresholds_and_use_current_reads():
    from sqlalchemy.dialects import mysql
    svc, db = service()
    db.scalar.side_effect = [9, 99, 49, 9]
    await svc._enforce_send_limits("receiver")
    for call in db.scalar.await_args_list:
        assert "FOR UPDATE" in str(call.args[0].compile(dialect=mysql.dialect())).upper()


def test_size_limit_uses_actual_file_not_stale_metadata(tmp_path, monkeypatch):
    import server.storage.transfer_service as module
    svc, _ = service()
    path = tmp_path / "large"
    path.write_bytes(b"12345")
    monkeypatch.setattr(module, "MAX_TRANSFER_FILE_BYTES", 4, raising=False)
    monkeypatch.setattr(module, "storage_path_for", lambda *args: path)
    with pytest.raises(StorageValidationError):
        svc._source_size(SimpleNamespace(storage_key="key", size_bytes=0))


@pytest.mark.asyncio
async def test_create_enforces_limits_before_reserving_space():
    svc, db = service()
    db.scalar.side_effect = [None, "sender", None]
    svc._source = AsyncMock(return_value=SimpleNamespace(id="file"))
    svc._recipient = AsyncMock(return_value=SimpleNamespace(id="receiver"))
    svc._enforce_send_limits = AsyncMock(side_effect=StorageValidationError("limit"))
    svc._recipient_quota = AsyncMock()
    with pytest.raises(StorageValidationError, match="limit"):
        await svc.create("file", "receiver", "new-key")
    svc._recipient_quota.assert_not_awaited()
    from sqlalchemy.dialects import mysql
    assert "ORDER BY" in str(db.scalar.await_args_list[1].args[0].compile(dialect=mysql.dialect())).upper()
    assert "FOR UPDATE" in str(db.scalar.await_args_list[1].args[0].compile(dialect=mysql.dialect())).upper()


@pytest.mark.asyncio
async def test_idempotent_retry_returns_existing_without_consuming_limit():
    svc, db = service()
    row = SimpleNamespace(id="existing")
    db.scalar.side_effect = [row]
    svc.serialize = AsyncMock(return_value={"id": "existing"})
    svc._enforce_send_limits = AsyncMock(side_effect=AssertionError("must not rate-limit retries"))
    assert await svc.create("file", "receiver", "same-key") == {"id": "existing"}


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,count,age,status", [
    ("minute",10,10,"cancelled"),
    ("day",100,3600,"accepted"),
    ("total_pending",50,172800,"pending"),
    ("recipient_pending",10,172800,"pending"),
])
async def test_real_queries_limit_sends_across_recipients_and_terminal_states(kind,count,age,status):
    from datetime import datetime, timedelta, timezone
    from sqlalchemy import create_engine
    engine = create_engine("sqlite://")
    svc, _ = service()
    with engine.connect() as connection:
        connection.exec_driver_sql("CREATE TABLE nlp_file_transfers (id TEXT, sender_user_id TEXT, recipient_user_id TEXT, status TEXT, created_at DATETIME)")
        timestamp = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=age)
        for i in range(count):
            receiver = "receiver" if kind == "recipient_pending" else f"r-{i}"
            connection.exec_driver_sql("INSERT INTO nlp_file_transfers VALUES (?,?,?,?,?)", (str(i), "sender", receiver, status, timestamp.isoformat(" ")))
        class Database:
            async def scalar(self, query):
                return connection.execute(query).scalar()
        svc.db = Database()
        with pytest.raises(StorageValidationError):
            await svc._enforce_send_limits("receiver")
    engine.dispose()


def test_rate_limit_maps_to_http_429():
    from server.storage.controller import _write_error
    from server.storage.transfer_service import TransferRateLimited
    assert _write_error(TransferRateLimited("limit")).status_code == 429


def test_actual_size_ignores_stale_catalog_size(tmp_path, monkeypatch):
    import server.storage.transfer_service as module
    svc, _ = service()
    path = tmp_path / "source"
    path.write_bytes(b"actual")
    monkeypatch.setattr(module, "storage_path_for", lambda *args: path)
    assert svc._source_size(SimpleNamespace(storage_key="key", size_bytes=0)) == 6
