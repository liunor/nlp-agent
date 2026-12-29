"""MySQL seam tests for the account storage ledger.

These tests are skipped when the configured integration database is absent, but
run against the migrated schema in CI.  They intentionally exercise the
public quota service rather than private SQL aggregation helpers.
"""

from __future__ import annotations

import os
import asyncio
import shutil
from contextlib import nullcontext
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import delete, event, null, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from core.identity import AuthenticatedPrincipal
from gateway.contracts import TurnStatus
from gateway.mysql_repository import MySQLGatewayRepository
from server.infrastructure.mysql import DatabaseConfig, create_engine, create_session_factory
from server.infrastructure.mysql.models import (
    ConversationMessageModel,
    ConversationModel,
    LangGraphCheckpointBlobModel,
    LangGraphCheckpointModel,
    LangGraphCheckpointWriteModel,
    StorageAccountModel,
    StorageReservationModel,
    ToolCallModel,
    TurnModel,
    WorkspaceModel,
    UserModel,
)
from server.storage.policy import StorageBucket, policy_with_overrides
from server.storage.errors import StorageQuotaReason
from server.storage.quota import AsyncStorageQuota, StorageQuotaExceeded, SyncStorageQuota
from server.storage.service import StorageService, reconcile_all_storage_accounts, storage_root
import server.storage.quota as quota_module


class _StorageUploadProbe:
    filename = "storage-service-probe.txt"
    content_type = "text/plain"

    async def read(self, _limit: int = -1) -> bytes:
        return b"storage service probe"


@pytest.fixture
async def mysql_session_factory():
    database_url = os.getenv("NLP_AGENT_DATABASE_URL")
    if not database_url:
        pytest.skip("MySQL integration database is not configured")
    engine = create_engine(DatabaseConfig(database_url))
    try:
        yield create_session_factory(engine)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_web_session_title_changes_and_delete_match_storage(mysql_session_factory):
    from datetime import datetime

    from server.agent.session_service import DatabaseSessionService
    from server.session.summary import _write_title

    async with mysql_session_factory() as session:
        owner, workspace = str(uuid4()), str(uuid4())
        session.add(WorkspaceModel(id=workspace, slug=f"session-{workspace[:12]}", name="Test"))
        session.add(UserModel(id=owner, username=f"session-{owner[:12]}", password_hash="test", display_name="Test"))
        await session.flush()
        # Run the real service transactions in savepoints under the fixture rollback.
        factory = async_sessionmaker(await session.connection(), expire_on_commit=False, join_transaction_mode="create_savepoint")
        service = DatabaseSessionService(factory)
        principal = AuthenticatedPrincipal(user_id=owner, roles={"student"}, workspace_ids={workspace})
        sid = (await service.create(principal, workspace_id=workspace)).session_id

        async def check_balance():
            actual = (await session.execute(select(
                StorageAccountModel.core_used_bytes, StorageAccountModel.core_reserved_bytes,
            ).where(StorageAccountModel.owner_user_id == owner))).one()
            expected, _ = await quota_module._async_reconcile(session, owner)
            assert actual == (expected, 0)

        await check_balance()
        async with factory.begin() as db:
            quota = AsyncStorageQuota(db, owner_user_id=owner, roles=None)
            async with quota.track_title_change(sid):
                assert await _write_title(db, sid, "自动标题🌍", datetime(2026, 1, 1))
        await check_balance()
        for title in ("短", "短", "长" * 260):
            await service.rename(principal, sid, title)
            await check_balance()
        async with factory.begin() as db:
            quota = AsyncStorageQuota(db, owner_user_id=owner, roles=None)
            async with quota.track_title_change(sid):
                assert not await _write_title(db, sid, "被拒绝的自动标题", datetime(2026, 1, 2))
        await check_balance()
        await service.rename(principal, sid, "短")
        async with factory.begin() as db:
            account = await db.scalar(select(StorageAccountModel).where(StorageAccountModel.owner_user_id == owner))
            account.core_quota_override_bytes = account.core_used_bytes
        with pytest.raises(StorageQuotaExceeded):
            await service.rename(principal, sid, "超出额度的标题")
        assert await session.scalar(select(ConversationModel.title).where(ConversationModel.id == sid)) == "短"
        await check_balance()
        async with factory.begin() as db:
            db.add(TurnModel(id=str(uuid4()), conversation_id=sid, workspace_id=workspace,
                             user_id=owner, input_text="你好", result_text="你好🌍", status="completed"))
            await db.flush()
            await AsyncStorageQuota(db, owner_user_id=owner, roles=principal.roles).reconcile()
        await service.delete(principal, sid)
        await check_balance()


@pytest.mark.asyncio
async def test_turn_changes_match_full_usage_without_repeated_scans(mysql_session_factory, monkeypatch) -> None:
    from core.learning import TeachingMaterials
    from core.session_context import SessionContext
    from gateway.dispatch import ExecutionAuthorizationContext, TurnTask
    from gateway.redis_transport import TurnTaskCodec

    async with mysql_session_factory() as session:
        workspace_id = await session.scalar(select(WorkspaceModel.id).limit(1))
        if not workspace_id:
            pytest.skip("migrated database has no workspace fixture")
        owner = str(uuid4())
        session.add(UserModel(id=owner, username=f"quota-{owner[:12]}", password_hash="test", display_name="Quota Test"))
        await session.flush()

        def exercise(connection):
            # Keep the repository's transactions inside this test's rollback.
            repo = object.__new__(MySQLGatewayRepository)
            repo._engine = SimpleNamespace(begin=lambda: nullcontext(connection), connect=lambda: nullcontext(connection))
            ledger = SyncStorageQuota(connection, owner_user_id=owner)
            measure = ledger._reconcile
            scans = []

            def count_scan(self):
                scans.append(self.owner_user_id)
                return measure()

            monkeypatch.setattr(SyncStorageQuota, "_reconcile", count_scan)

            def check_balance():
                account = connection.execute(select(
                    StorageAccountModel.core_used_bytes, StorageAccountModel.core_reserved_bytes,
                ).where(StorageAccountModel.owner_user_id == owner)).one()
                assert account == (measure()[0], 0)
                assert scans == [owner]  # Only the initial account bootstrap.

            first = str(uuid4())
            for conversation in (first, first, str(uuid4())):
                turn = str(uuid4())
                args = dict(turn_id=turn, session_id=conversation, workspace_id=workspace_id,
                            user_id=owner, input_text="你好🌍", idempotency_key=turn)
                assert not repo.create_turn(**args)[1]
                assert repo.create_turn(**args)[1]
                check_balance()
                task = TurnTask(
                    context=SessionContext(session_id=conversation, user_id=owner), turn_id=turn, content="你好🌍",
                    learning_context=None, learning_progress=None, exercise_state=None,
                    teaching_materials=TeachingMaterials(), guided_session_id=None, exercise_session_id=None,
                    authorization=ExecutionAuthorizationContext(owner, workspace_id, 3),
                )
                repo.update_turn(turn, TurnStatus.RUNNING, dispatch_payload=TurnTaskCodec.dumps(task), final_text="部分回复")
                check_balance()
                repo.update_turn(turn, TurnStatus.COMPLETED, final_text="好")
                repo.update_turn(turn, TurnStatus.COMPLETED, final_text="重复提交")
                assert repo.get_turn(turn).final_text == "好"
                check_balance()

        await (await session.connection()).run_sync(exercise)


@pytest.mark.asyncio
async def test_reconcile_counts_legacy_messages_and_tool_calls(mysql_session_factory) -> None:
    async with mysql_session_factory() as session:
        await session.begin()
        try:
            workspace_id = await session.scalar(select(WorkspaceModel.id).limit(1))
            if workspace_id is None:
                pytest.skip("migrated database has no workspace fixture")
            user_id = str(uuid4())
            conversation_id = str(uuid4())
            turn_id = str(uuid4())
            session.add(UserModel(id=user_id, username=f"quota-{uuid4().hex[:12]}", password_hash="test", display_name="Quota Test"))
            await session.flush()
            session.add(
                ConversationModel(
                    id=conversation_id,
                    workspace_id=workspace_id,
                    owner_user_id=user_id,
                    title="legacy conversation",
                )
            )
            await session.flush()
            session.add(
                TurnModel(
                    id=turn_id,
                    conversation_id=conversation_id,
                    workspace_id=workspace_id,
                    user_id=user_id,
                    input_text="legacy input",
                )
            )
            await session.flush()
            session.add(
                ConversationMessageModel(
                    id=str(uuid4()),
                    conversation_id=conversation_id,
                    turn_id=turn_id,
                    sequence=1,
                    role="user",
                    content="legacy message",
                )
            )
            session.add(
                ToolCallModel(
                    id=str(uuid4()),
                    turn_id=turn_id,
                    operation_id="legacy-op",
                    claim_generation=0,
                    tool_name="legacy-tool",
                    idempotency_key=f"{turn_id}:legacy-op",
                    request_json={"request": "x" * 128},
                    result_json={"result": "y" * 128},
                )
            )
            await session.flush()

            assert await reconcile_all_storage_accounts(session) >= 1
            account = await session.scalar(
                select(StorageAccountModel).where(StorageAccountModel.owner_user_id == user_id)
            )
            assert account is not None
            assert account.core_used_bytes >= 256
        finally:
            await session.rollback()


@pytest.mark.asyncio
async def test_binary_checkpoint_usage_matches_admission_and_usage_view(mysql_session_factory) -> None:
    """Opaque bytes and SQL NULL must count equally in both MySQL adapters.

    Everything is scoped to a fresh user and rolled back. In particular, no
    global reconciliation or existing account data is modified by this test.
    """
    async with mysql_session_factory() as session:
        await session.begin()
        try:
            workspace_id, user_id, conversation_id, turn_id = (str(uuid4()) for _ in range(4))
            session.add(WorkspaceModel(id=workspace_id, slug=f"binary-{uuid4().hex[:12]}", name="Binary Test"))
            title, input_text = "二进制计数", "保留原始字节"
            session.add(UserModel(id=user_id, username=f"binary-{uuid4().hex[:12]}", password_hash="test", display_name="Binary Test"))
            await session.flush()
            session.add(ConversationModel(id=conversation_id, workspace_id=workspace_id, owner_user_id=user_id, title=title))
            await session.flush()
            session.add(TurnModel(id=turn_id, conversation_id=conversation_id, workspace_id=workspace_id,
                                  user_id=user_id, input_text=input_text, learning_state_json=null()))
            await session.flush()

            # MsgPack-like data deliberately starts with invalid UTF-8 and
            # contains NUL, quotes and a valid multibyte character sequence.
            payloads = (b"\x81\xff\x00checkpoint", b"\xc4\x02\xfe\xff", b"\xff\x00'\"" + "课".encode(), b"\x92\x00\xc1write")
            session.add(LangGraphCheckpointModel(
                id=str(uuid4()), thread_id=conversation_id, workspace_id=workspace_id, owner_user_id=user_id,
                checkpoint_ns="", checkpoint_id="checkpoint-1", checkpoint_type="msgpack",
                checkpoint_blob=payloads[0], metadata_type="msgpack", metadata_blob=payloads[1],
            ))
            session.add(LangGraphCheckpointBlobModel(
                id=str(uuid4()), thread_id=conversation_id, workspace_id=workspace_id, owner_user_id=user_id,
                checkpoint_ns="", channel="messages", version="1", value_type="msgpack", value_blob=payloads[2],
            ))
            session.add(LangGraphCheckpointWriteModel(
                id=str(uuid4()), thread_id=conversation_id, workspace_id=workspace_id, owner_user_id=user_id,
                checkpoint_ns="", checkpoint_id="checkpoint-1", task_id="task-1", write_index=0,
                channel="messages", value_type="msgpack", value_blob=payloads[3], task_path="",
            ))
            await session.flush()
            expected = len(conversation_id.encode()) + len(title.encode()) + len(input_text.encode()) + sum(map(len, payloads))
            principal = AuthenticatedPrincipal(user_id=user_id, workspace_ids=frozenset({str(workspace_id)}),
                                               roles=frozenset({"student"}))
            service = StorageService(session, principal, str(workspace_id))
            assert await service._core_used_from_db() == expected
            usage = await service.usage()
            assert usage["core"]["committed_used_bytes"] == expected
            connection = await session.connection()
            sync_usage = await connection.run_sync(
                lambda sync: SyncStorageQuota(sync, owner_user_id=user_id, roles={"student"})._reconcile()
            )
            assert sync_usage == (expected, 0)

            account = await session.scalar(select(StorageAccountModel).where(StorageAccountModel.owner_user_id == user_id))
            account.core_quota_override_bytes = expected
            await session.flush()
            # The UI total and both admission paths now agree on the boundary.
            with pytest.raises(StorageQuotaExceeded) as async_error:
                await service.quota.reserve(StorageBucket.CORE, 1, resource_type="binary-test")
            assert async_error.value.reason == StorageQuotaReason.CORE
            with pytest.raises(StorageQuotaExceeded) as sync_error:
                await connection.run_sync(lambda sync: SyncStorageQuota(sync, owner_user_id=user_id,
                                           roles={"student"}).reserve(StorageBucket.CORE, 1, resource_type="binary-test"))
            assert sync_error.value.reason == StorageQuotaReason.CORE
        finally:
            await session.rollback()


@pytest.mark.asyncio
async def test_finalize_rejects_measured_usage_after_write(mysql_session_factory) -> None:
    async with mysql_session_factory() as session:
        await session.begin()
        try:
            workspace_id = await session.scalar(select(WorkspaceModel.id).limit(1))
            if workspace_id is None:
                pytest.skip("migrated database has no workspace fixture")
            user_id = str(uuid4())
            session.add(UserModel(id=user_id, username=f"quota-{uuid4().hex[:12]}", password_hash="test", display_name="Quota Test"))
            await session.flush()
            quota = AsyncStorageQuota(session, owner_user_id=user_id, roles={"student"})
            reservation = await quota.reserve(
                StorageBucket.CORE,
                1,
                resource_type="integration-test",
            )
            account = await session.scalar(
                select(StorageAccountModel).where(StorageAccountModel.owner_user_id == user_id)
            )
            assert account is not None
            account.core_quota_override_bytes = 16
            await session.flush()
            quota.policy = policy_with_overrides(
                quota.policy,
                {"core_quota_bytes": 16},
            )
            session.add(
                ConversationModel(
                    id=str(uuid4()),
                    workspace_id=workspace_id,
                    owner_user_id=user_id,
                    title="x" * 128,
                )
            )
            await session.flush()
            with pytest.raises(StorageQuotaExceeded):
                await quota.finalize(reservation, reconcile=True)
        finally:
            await session.rollback()


@pytest.mark.asyncio
async def test_concurrent_reservations_cannot_oversubscribe_account(mysql_session_factory) -> None:
    user_id = str(uuid4())
    async with mysql_session_factory() as session:
        async with session.begin():
            session.add(UserModel(id=user_id, username=f"quota-{uuid4().hex[:12]}", password_hash="test", display_name="Quota Test"))
            await session.flush()
            quota = AsyncStorageQuota(session, owner_user_id=user_id, roles={"student"})
            await quota.reconcile()
            account = await session.scalar(select(StorageAccountModel).where(StorageAccountModel.owner_user_id == user_id))
            assert account is not None
            account.core_quota_override_bytes = 100

    async def reserve_once() -> str:
        async with mysql_session_factory() as session:
            async with session.begin():
                quota = AsyncStorageQuota(session, owner_user_id=user_id, roles={"student"})
                try:
                    await quota.reserve(StorageBucket.CORE, 60, resource_type="concurrency-test")
                except StorageQuotaExceeded:
                    return "rejected"
                return "accepted"

    try:
        results = await asyncio.gather(reserve_once(), reserve_once())
        assert sorted(results) == ["accepted", "rejected"]
    finally:
        async with mysql_session_factory() as session:
            async with session.begin():
                await session.execute(delete(StorageReservationModel).where(StorageReservationModel.owner_user_id == user_id))
                await session.execute(delete(StorageAccountModel).where(StorageAccountModel.owner_user_id == user_id))
                await session.execute(delete(UserModel).where(UserModel.id == user_id))


@pytest.mark.asyncio
async def test_concurrent_reservations_cannot_oversubscribe_global_pool(mysql_session_factory, monkeypatch) -> None:
    monkeypatch.setattr(quota_module.settings, "NLP_AGENT_STORAGE_GLOBAL_DATA_LIMIT_BYTES", 100)
    user_ids = [str(uuid4()), str(uuid4())]
    async with mysql_session_factory() as session:
        async with session.begin():
            for user_id in user_ids:
                session.add(UserModel(id=user_id, username=f"quota-{uuid4().hex[:12]}", password_hash="test", display_name="Quota Test"))
            await session.flush()
            for user_id in user_ids:
                await AsyncStorageQuota(session, owner_user_id=user_id, roles={"student"}).reconcile()

    async def reserve_once(user_id: str) -> str:
        async with mysql_session_factory() as session:
            async with session.begin():
                quota = AsyncStorageQuota(session, owner_user_id=user_id, roles={"student"})
                try:
                    await quota.reserve(StorageBucket.CORE, 60, resource_type="global-concurrency-test")
                except StorageQuotaExceeded:
                    return "rejected"
                return "accepted"

    try:
        results = await asyncio.gather(*(reserve_once(user_id) for user_id in user_ids))
        assert sorted(results) == ["accepted", "rejected"]
    finally:
        async with mysql_session_factory() as session:
            async with session.begin():
                for user_id in user_ids:
                    await session.execute(delete(StorageReservationModel).where(StorageReservationModel.owner_user_id == user_id))
                    await session.execute(delete(StorageAccountModel).where(StorageAccountModel.owner_user_id == user_id))
                    await session.execute(delete(UserModel).where(UserModel.id == user_id))


@pytest.mark.asyncio
async def test_startup_reconcile_sees_writes_committed_while_waiting_for_pool(mysql_session_factory):
    owner, sid = str(uuid4()), str(uuid4())
    async with mysql_session_factory.begin() as db:
        workspace = await db.scalar(select(WorkspaceModel.id).limit(1))
        if workspace is None:
            pytest.skip("migrated database has no workspace fixture")
        db.add(UserModel(id=owner, username=f"reconcile-{owner[:12]}", password_hash="test", display_name="Test"))
        await db.flush()
        db.add(ConversationModel(id=sid, owner_user_id=owner, workspace_id=workspace, title=""))
        await db.flush()
        await AsyncStorageQuota(db, owner_user_id=owner, roles={"student"}).reconcile()

    attempting_lock = asyncio.Event()

    def observe_pool_lock(_conn, _cursor, sql, _params, _context, _many):
        if "nlp_storage_pool_lock" in sql and "FOR UPDATE" in sql:
            attempting_lock.set()

    async def reconcile():
        async with mysql_session_factory.begin() as db:
            connection = await db.connection()
            event.listen(connection.sync_connection, "before_cursor_execute", observe_pool_lock)
            try:
                await reconcile_all_storage_accounts(db)
            finally:
                event.remove(connection.sync_connection, "before_cursor_execute", observe_pool_lock)

    task = None
    try:
        async with mysql_session_factory.begin() as writer:
            quota = AsyncStorageQuota(writer, owner_user_id=owner, roles={"student"})
            async with quota.track_title_change(sid):
                conversation = await writer.get(ConversationModel, sid)
                conversation.title = "Updated"
                await writer.flush()
                task = asyncio.create_task(reconcile())
                await asyncio.wait_for(attempting_lock.wait(), timeout=5)
        await asyncio.wait_for(task, timeout=15)
        async with mysql_session_factory() as db:
            balance = await db.scalar(select(StorageAccountModel.core_used_bytes).where(
                StorageAccountModel.owner_user_id == owner,
            ))
            assert balance == len(sid.encode("utf-8")) + len(b"Updated")
    finally:
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        async with mysql_session_factory.begin() as db:
            await db.execute(delete(StorageReservationModel).where(StorageReservationModel.owner_user_id == owner))
            await db.execute(delete(StorageAccountModel).where(StorageAccountModel.owner_user_id == owner))
            await db.execute(delete(ConversationModel).where(ConversationModel.id == sid))
            await db.execute(delete(UserModel).where(UserModel.id == owner))


@pytest.mark.asyncio
async def test_new_file_and_folder_responses_load_server_defaults(mysql_session_factory) -> None:
    """Async ORM serialization must not trigger an implicit MissingGreenlet load.

    ``created_at``, ``updated_at`` and ``status`` are MySQL server defaults.
    After ``flush`` SQLAlchemy expires them, so the service must explicitly
    refresh a newly inserted row before returning its JSON representation.
    """

    async with mysql_session_factory() as session:
        workspace_id = await session.scalar(select(WorkspaceModel.id).limit(1))
        if workspace_id is None:
            pytest.skip("migrated database has no workspace fixture")
        user_id = str(uuid4())
        session.add(
            UserModel(
                id=user_id,
                username=f"storage-probe-{uuid4().hex[:12]}",
                password_hash="test",
                display_name="Storage Probe",
            )
        )
        await session.flush()
        principal = AuthenticatedPrincipal(
            user_id=user_id,
            workspace_ids=frozenset({str(workspace_id)}),
            roles=frozenset({"student"}),
        )
        user_root = storage_root() / str(workspace_id) / user_id
        try:
            service = StorageService(session, principal, str(workspace_id))
            folder = await service.create_folder("probe-folder")
            assert folder["kind"] == "folder"
            uploaded = await service.create_file(_StorageUploadProbe(), folder["id"])
            assert uploaded["kind"] == "file"
            assert uploaded["created_at"]
            assert uploaded["updated_at"]
        finally:
            await session.rollback()
            if user_root.is_dir():
                shutil.rmtree(user_root)
