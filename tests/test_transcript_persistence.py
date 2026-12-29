"""Exercise real SQLAlchemy inserts and rollback in an isolated in-memory transaction."""

from unittest.mock import Mock

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from sqlalchemy import create_engine, event, select
from sqlalchemy.pool import StaticPool

from configs.settings import settings
from gateway.execution_fence import LostTurnClaimError, TurnWriteFence, bind_turn_write_fence
from server.agent import session_storage
from server.infrastructure.mysql import sync_engine
from server.infrastructure.mysql.models import ConversationTranscriptModel
from server.storage import quota


@pytest.fixture
def transcript_db(monkeypatch):
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    batches = []

    @event.listens_for(engine, "connect")
    def compatibility(db, _record):
        db.create_collation("ascii_bin", lambda a, b: (a > b) - (a < b))
        db.create_function("utc_timestamp", 1, lambda _: "2026-01-01 00:00:00.000000")
        db.create_function("octet_length", 1, lambda x: len(x.encode("utf-8")))

    @event.listens_for(engine, "before_cursor_execute")
    def capture(_conn, _cursor, statement, parameters, _context, many):
        if statement.startswith("INSERT INTO nlp_conversation_transcripts"):
            batches.append(len(parameters) if many else 1)

    ConversationTranscriptModel.__table__.create(engine)
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE nlp_conversations(id, owner_user_id, workspace_id, status)")
        conn.exec_driver_sql("INSERT INTO nlp_conversations VALUES ('s', 'u', 'w', 'active')")
    ledger = Mock()
    monkeypatch.setattr(settings, "NLP_AGENT_DATABASE_URL", "mysql+pymysql://unused")
    monkeypatch.setattr(sync_engine, "configured_engine", lambda *_: engine)
    monkeypatch.setattr(sync_engine, "release_engine", Mock())
    monkeypatch.setattr(quota, "SyncStorageQuota", Mock(return_value=ledger))
    try:
        yield engine, batches, ledger
    finally:
        engine.dispose()


def read_rows(engine):
    with engine.connect() as conn:
        rows = conn.execute(select(ConversationTranscriptModel.__table__)).mappings()
        return {row.message_uuid: row for row in rows}


async def test_batching_preserves_chain_metadata_and_filters_internal_context(transcript_db, monkeypatch):
    engine, batches, ledger = transcript_db
    monkeypatch.setattr(session_storage, "_TRANSCRIPT_BATCH_SIZE", 2)
    usage = {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4}
    messages = [
        SystemMessage(id="a", content="课堂"),
        HumanMessage(id="b", content="你好🌍"),
        SystemMessage(id="hidden", content="private", additional_kwargs={"internal_context": True}),
        AIMessage(id="c", content="", tool_calls=[{"name": "search", "args": {}, "id": "call"}]),
        ToolMessage(id="d", content="资料", tool_call_id="call"),
        AIMessage(id="e", content="结论", usage_metadata=usage),
    ]
    await session_storage.record_transcript("s", messages, user_id="u", workspace_id="w")
    rows = read_rows(engine)
    assert batches == [2, 2, 1]
    assert set(rows) == set("abcde")
    assert [rows[k].parent_uuid for k in "abcde"] == [None, "a", "b", "c", "d"]
    assert [rows[k].role for k in "abcde"] == ["system", "user", "assistant", "tool", "assistant"]
    assert rows["b"].content_json == {"content": "你好🌍"}
    assert rows["c"].tool_json == {"tool_calls": messages[3].tool_calls}
    assert rows["e"].usage_json == usage
    initial = ledger.settle_core_change.call_args.args[0]
    assert initial > 0
    await session_storage.record_transcript("s", messages, user_id="u", workspace_id="w")
    ledger.settle_core_change.assert_called_with(0, resource_type="conversation_transcript", resource_key="s")
    batches.clear()
    await session_storage.record_transcript("s", [], user_id="u", workspace_id="w")
    assert not batches and not read_rows(engine)
    ledger.settle_core_change.assert_called_with(-initial, resource_type="conversation_transcript", resource_key="s")
    ledger.reconcile.assert_not_called()


async def test_long_transcript_keeps_its_chain_and_rolls_back_on_a_later_batch_error(transcript_db):
    engine, batches, ledger = transcript_db
    messages = [HumanMessage(id=str(i), content=f"old {i}") for i in range(130)]
    await session_storage.record_transcript("s", messages, user_id="u", workspace_id="w")
    assert batches == [64, 64, 2]
    rows = read_rows(engine)
    assert len(rows) == 130
    assert [rows[str(i)].parent_uuid for i in (64, 128)] == ["63", "127"]
    batches.clear()
    ledger.reset_mock()

    @event.listens_for(engine, "before_cursor_execute")
    def fail_second_batch(_conn, _cursor, statement, _parameters, _context, _many):
        if statement.startswith("INSERT INTO nlp_conversation_transcripts") and len(batches) == 2:
            raise RuntimeError("insert interrupted")

    with pytest.raises(RuntimeError, match="insert interrupted"):
        await session_storage.record_transcript(
            "s", [AIMessage(id=str(i), content="new") for i in range(130)], user_id="u", workspace_id="w",
        )
    assert batches == [64, 64]
    assert read_rows(engine) == rows
    ledger.settle_core_change.assert_not_called()


async def test_failed_finalization_rolls_back_snapshot_and_all_batches(transcript_db, monkeypatch):
    engine, batches, ledger = transcript_db
    await session_storage.record_transcript("s", [HumanMessage(id="old", content="old")], user_id="u", workspace_id="w")
    monkeypatch.setattr(session_storage, "_TRANSCRIPT_BATCH_SIZE", 2)
    batches.clear()
    ledger.settle_core_change.side_effect = RuntimeError("quota failed")
    with pytest.raises(RuntimeError, match="quota failed"):
        await session_storage.record_transcript(
            "s", [HumanMessage(id=str(i), content="new") for i in range(5)], user_id="u", workspace_id="w",
        )
    assert batches == [2, 2, 1]
    assert set(read_rows(engine)) == {"old"}


@pytest.mark.parametrize("content", ["x", "old", "longer🌍"])
async def test_low_disk_blocks_nonempty_rewrite_before_delete(transcript_db, monkeypatch, content):
    engine, batches, ledger = transcript_db
    await session_storage.record_transcript("s", [HumanMessage(id="old", content="old")], user_id="u", workspace_id="w")
    batches.clear()
    ledger.reset_mock()
    check = Mock(return_value=False)
    monkeypatch.setattr(quota, "_disk_has_floor", check)
    with pytest.raises(quota.StorageQuotaExceeded) as caught:
        await session_storage.record_transcript("s", [HumanMessage(id="new", content=content)], user_id="u", workspace_id="w")
    assert caught.value.reason == quota.StorageQuotaReason.DISK
    assert check.call_args.args[0] >= len(content.encode("utf-8"))
    assert not batches and set(read_rows(engine)) == {"old"}
    ledger.begin_core_change.assert_not_called()
    await session_storage.record_transcript("s", [], user_id="u", workspace_id="w")
    assert not read_rows(engine)
    check.assert_called_once()


async def test_wrong_owner_or_lost_claim_cannot_replace_snapshot(transcript_db):
    engine, batches, ledger = transcript_db
    messages = [AIMessage(id="answer", content="no write")]
    with pytest.raises(PermissionError):
        await session_storage.record_transcript("s", messages, user_id="other", workspace_id="w")
    fence = TurnWriteFence("turn", 1, "worker", revoked=True)
    with bind_turn_write_fence(fence), pytest.raises(LostTurnClaimError):
        await session_storage.record_transcript("s", messages, user_id="u", workspace_id="w", turn_id="turn")
    assert not batches and not read_rows(engine)
    ledger.begin_core_change.assert_not_called()
