import asyncio
import os
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from server.infrastructure.mysql.config import DatabaseConfig
from server.infrastructure.mysql.engine import create_engine
from server.infrastructure.mysql.langgraph_checkpointer import (
    MySQLCheckpointSaver,
    _retry_mysql_transaction,
)


@pytest.mark.asyncio
async def test_mysql_transaction_retries_deadlocks_from_a_fresh_transaction():
    attempts = 0

    async def operation():
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise OperationalError(
                "INSERT",
                {},
                RuntimeError(1213, "Deadlock found when trying to get lock"),
            )
        return "stored"

    assert await _retry_mysql_transaction(operation) == "stored"
    assert attempts == 3


@pytest.mark.asyncio
async def test_mysql_checkpoint_round_trip_and_idempotent_writes(monkeypatch):
    url = os.environ.get("NLP_AGENT_DATABASE_URL")
    if not url:
        pytest.skip("requires NLP_AGENT_DATABASE_URL")
    engine = create_engine(DatabaseConfig(url=url))
    saver = MySQLCheckpointSaver(engine)
    thread_id = f"test-{uuid.uuid4()}"
    workspace_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    other_workspace_id = str(uuid.uuid4())
    other_user_id = str(uuid.uuid4())
    config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": "", "workspace_id": workspace_id, "user_id": user_id}}
    checkpoint = {
        "v": 1, "id": "00000000-0000-0000-0000-000000000001", "ts": "2026-08-01T00:00:00Z",
        "channel_values": {"messages": ["hello", "中文🌍", b"\xff\x00"]}, "channel_versions": {"messages": "1"},
        "versions_seen": {}, "updated_channels": ["messages"],
    }
    async with engine.begin() as connection:
        for current_workspace_id in (workspace_id, other_workspace_id):
            await connection.execute(
                text(
                    "INSERT INTO nlp_workspaces (id, slug, name, status) "
                    "VALUES (:id, :slug, :name, 'active')"
                ),
                {
                    "id": current_workspace_id,
                    "slug": f"checkpoint-{current_workspace_id[:12]}",
                    "name": "Checkpoint test workspace",
                },
            )
        for current_user_id in (user_id, other_user_id):
            await connection.execute(
                text(
                    "INSERT INTO nlp_users "
                    "(id, identity_id, username, password_hash, display_name, status) "
                    "VALUES (:id, :identity_id, :username, :password_hash, :display_name, 'active')"
                ),
                {
                    "id": current_user_id,
                    "identity_id": f"NV2{uuid.uuid4().hex[:13].upper()}",
                    "username": current_user_id,
                    "password_hash": "test-only-not-a-login-hash",
                    "display_name": "Checkpoint test user",
                },
            )
        await connection.execute(
            text(
                "INSERT INTO nlp_conversations "
                "(id, workspace_id, owner_user_id, title) "
                "VALUES (:id, :workspace_id, :owner_user_id, :title)"
            ),
            {
                "id": thread_id,
                "workspace_id": workspace_id,
                "owner_user_id": user_id,
                "title": "Checkpoint integration test",
            },
        )

    from server.storage import quota as quota_module

    full_reconciliations = 0
    original_reconcile = quota_module._async_reconcile

    async def count_reconciliations(*args, **kwargs):
        nonlocal full_reconciliations
        full_reconciliations += 1
        return await original_reconcile(*args, **kwargs)

    monkeypatch.setattr(quota_module, "_async_reconcile", count_reconciliations)

    async def assert_ledger_matches_storage():
        async with saver._sessions() as session:
            measured, _ = await original_reconcile(session, user_id)
            used, reserved = (await session.execute(text(
                "SELECT core_used_bytes,core_reserved_bytes FROM nlp_storage_accounts "
                "WHERE owner_user_id=:owner"
            ), {"owner": user_id})).one()
            assert used == measured
            assert reserved == 0

    try:
        stored = await saver.aput(config, checkpoint, {"source": "input", "step": 1}, {"messages": "1"})
        await saver.aput_writes(stored, [("tasks", {"state": "pending"})], "task-1")
        await saver.aput_writes(stored, [("tasks", {"state": "duplicate"})], "task-1")
        await asyncio.gather(
            *(
                saver.aput_writes(
                    stored,
                    [
                        ("first", {"task": index, "slot": 0}),
                        ("second", {"task": index, "slot": 1}),
                    ],
                    f"parallel-{index:02d}",
                )
                for index in range(24)
            )
        )
        await saver.aput_writes(stored, [("__error__", {"attempt": 1})], "task-error")
        await saver.aput_writes(stored, [("__error__", {"attempt": 2})], "task-error")
        await asyncio.gather(*(
            saver.aput_writes(stored, [("tasks", {"state": "ignored"})], "task-1")
            for _ in range(6)
        ))
        await asyncio.gather(*(
            saver.aput(config, checkpoint, {"source": "input", "step": 1}, {"messages": "1"})
            for _ in range(6)
        ))

        conflicting = {
            "configurable": {
                **stored["configurable"],
                "workspace_id": other_workspace_id,
                "user_id": other_user_id,
            }
        }
        with pytest.raises(PermissionError, match="checkpoint conversation"):
            await saver.aput_writes(
                conflicting,
                [("tasks", {"state": "intruder"})],
                "fresh-intruder-task",
            )
        conflicting_checkpoint = {
            **checkpoint,
            "id": "00000000-0000-0000-0000-000000000002",
        }
        with pytest.raises(PermissionError, match="checkpoint conversation"):
            await saver.aput(
                conflicting,
                conflicting_checkpoint,
                {"source": "input", "step": 2},
                {"messages": "1"},
            )

        restored = await saver.aget_tuple(stored)
        assert restored is not None
        assert restored.checkpoint["channel_values"] == checkpoint["channel_values"]
        assert restored.metadata["source"] == "input"
        pending = {
            (task_id, channel): value
            for task_id, channel, value in restored.pending_writes
        }
        assert pending[("task-1", "tasks")] == {"state": "pending"}
        assert pending[("task-error", "__error__")] == {"attempt": 2}
        for index in range(24):
            task_id = f"parallel-{index:02d}"
            assert pending[(task_id, "first")] == {"task": index, "slot": 0}
            assert pending[(task_id, "second")] == {"task": index, "slot": 1}
        assert len(pending) == 50
        await assert_ledger_matches_storage()
        # Inserts, idempotent replay and parallel writes must not scan every
        # historical checkpoint while holding the current Turn/global lock.
        assert full_reconciliations == 1

        await saver.aput(config, checkpoint, {"source": "input", "step": 1}, {"messages": "1"})
        await assert_ledger_matches_storage()
        assert full_reconciliations == 1

        other_namespace = {"configurable": {**config["configurable"], "checkpoint_ns": "nested"}}
        await saver.aput(other_namespace, checkpoint, {"source": "input", "step": 1}, {"messages": "1"})
        await assert_ledger_matches_storage()
        assert full_reconciliations == 1

        expanded = {**checkpoint, "channel_values": {"messages": ["large" * 200]}}
        await saver.aput(config, expanded, {"source": "input", "step": 1}, {"messages": "1"})
        await assert_ledger_matches_storage()
        assert full_reconciliations == 1

        # A shrinking overwrite still uses the full reconciliation path:
        # finalize's incremental API only accepts nonnegative additions.
        await saver.aput(config, checkpoint, {"source": "input", "step": 1}, {"messages": "1"})
        await assert_ledger_matches_storage()
        assert full_reconciliations == 2

        await saver.aput_writes(stored, [("__error__", "large" * 200)], "task-error")
        await assert_ledger_matches_storage()
        assert full_reconciliations == 2
        await saver.aput_writes(stored, [("__error__", "small")], "task-error")
        await assert_ledger_matches_storage()
        assert full_reconciliations == 3

        # An underestimated reservation must still fail against the measured
        # final delta, rolling back payload rows and the reservation together.
        async with engine.begin() as connection:
            await connection.execute(text(
                "UPDATE nlp_storage_accounts SET core_quota_override_bytes=core_used_bytes+20 "
                "WHERE owner_user_id=:owner"
            ), {"owner": user_id})
        original_reserve = quota_module.AsyncStorageQuota.reserve

        async def underestimate(self, bucket, _amount_bytes, **kwargs):
            return await original_reserve(self, bucket, 1, **kwargs)

        rejected = {
            **expanded,
            "id": "00000000-0000-0000-0000-000000000003",
        }
        with monkeypatch.context() as context:
            context.setattr(quota_module.AsyncStorageQuota, "reserve", underestimate)
            with pytest.raises(quota_module.StorageQuotaExceeded):
                await saver.aput(config, rejected, {"source": "input", "step": 2}, {"messages": "new"})
        await assert_ledger_matches_storage()
        assert await saver.aget_tuple({"configurable": {
            **config["configurable"], "checkpoint_id": rejected["id"],
        }}) is None
    finally:
        async with engine.begin() as connection:
            await connection.execute(text("DELETE FROM nlp_langgraph_checkpoint_writes WHERE thread_id = :thread_id"), {"thread_id": thread_id})
            await connection.execute(text("DELETE FROM nlp_langgraph_checkpoint_blobs WHERE thread_id = :thread_id"), {"thread_id": thread_id})
            await connection.execute(text("DELETE FROM nlp_langgraph_checkpoints WHERE thread_id = :thread_id"), {"thread_id": thread_id})
            await connection.execute(
                text("DELETE FROM nlp_conversations WHERE id = :thread_id"),
                {"thread_id": thread_id},
            )
            await connection.execute(
                text("DELETE FROM nlp_users WHERE id IN (:first_id, :second_id)"),
                {"first_id": user_id, "second_id": other_user_id},
            )
            await connection.execute(
                text("DELETE FROM nlp_workspaces WHERE id IN (:first_id, :second_id)"),
                {"first_id": workspace_id, "second_id": other_workspace_id},
            )
        await saver.aclose()
