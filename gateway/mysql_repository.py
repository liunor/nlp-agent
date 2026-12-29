"""Synchronous GatewayRepository-compatible facade backed exclusively by MySQL.

The Gateway calls repository methods from worker threads, so this facade owns a
short SQLAlchemy transaction per command while the schema remains Alembic-only.
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import unquote

from sqlalchemy import bindparam, text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError

from core.learning import ExerciseState, LearningContext, LearningProgress, knowledge_point_ids
from core.observability.reset_lock import runtime_reset_lock, runtime_write_transaction
from core.user_settings import migrate_thinking_settings
from gateway.analytics_time import localize_turn_time
from gateway.book_distribution import build_workspace_distribution_plan, select_source_topics
from gateway.contracts import (
    GatewayEvent,
    GatewayEventType,
    AdmissionLimitError,
    KnowledgeBookRevisionConflictError,
    TeachingConfigurationError,
    TurnClaimMismatchError,
    TurnConflictError,
    TurnRecord,
    TurnStatus,
)
from server.storage.policy import StorageBucket
from server.storage.quota import SyncStorageQuota
from server.quota.contracts import AdmitTurn
from server.quota.fixed_turn import FixedTurnQuota
from server.quota.turns import finish_turn, task_from_state
from server.quota.service import QuotaService, retry_mysql_transaction
from server.infrastructure.mysql.config import DatabaseConfig
from server.infrastructure.mysql.sync_engine import create_engine, release_engine
from gateway.execution_fence import LostTurnClaimError, TurnWriteFence, current_turn_write_fence


_PRUNE_BATCH_SIZE = 200


def _now() -> datetime:
    return datetime.now(timezone.utc)


class MySQLGatewayRepository:
    fixed_turn_billing = True
    def __init__(
        self,
        url: str,
        *,
        knowledge_point_prompt_budget: int = 12_000,
        quota_enforcement: bool = False,
        database_config: DatabaseConfig | None = None,
    ) -> None:
        if not url.startswith("mysql+aiomysql://"):
            raise ValueError("MySQL Gateway repository requires mysql+aiomysql DSN")
        from configs.settings import settings
        config = database_config or DatabaseConfig.from_runtime({**settings.database_runtime, "url": url}, synchronous=True)
        self._engine = create_engine(url.replace("mysql+aiomysql://", "mysql+pymysql://"), pool_pre_ping=True,
            pool_size=config.pool_size, max_overflow=config.max_overflow,
            pool_timeout=config.pool_timeout_s, pool_recycle=config.pool_recycle_s,
            connect_args={"connect_timeout": config.connect_timeout_s,
                "init_command": f"SET SESSION max_execution_time = {config.statement_timeout_s * 1000}"})
        self._runtime_lock_enabled = True
        self.knowledge_point_prompt_budget = max(1, knowledge_point_prompt_budget)
        self.quota_service = FixedTurnQuota(self._engine)
        deployment_env = settings.NLP_AGENT_DEPLOYMENT_ENV.strip().lower()
        self._test_model_quota_tokens = (
            settings.NLP_AGENT_TEST_MODEL_QUOTA_TOKENS
            if deployment_env in {"test", "testing"}
            else None
        )

    def _runtime_begin(self):
        return runtime_write_transaction(
            self._engine, enabled=getattr(self, "_runtime_lock_enabled", False)
        )

    @staticmethod
    def _fence_condition(fence: TurnWriteFence | None, *, terminal_event: bool = False) -> tuple[str, dict[str, Any]]:
        if fence is None:
            return "", {}
        fence.require_valid()
        states = "('running','completed','failed','interrupted')" if terminal_event else "('running')"
        return (
            " AND claim_generation=:fence_generation AND claimed_by=:fence_owner"
            " AND lease_expires_at>UTC_TIMESTAMP(6) AND status IN " + states,
            {"fence_generation": fence.generation, "fence_owner": fence.worker_id},
        )

    def _lock_turn_for_write(self, connection: Connection, turn_id: str | None = None, *, terminal_event: bool = False) -> TurnWriteFence | None:
        fence = current_turn_write_fence()
        if fence is None:
            return None
        fence.require_valid(turn_id)
        condition, parameters = self._fence_condition(fence, terminal_event=terminal_event)
        row = connection.execute(
            text("SELECT id FROM nlp_turns WHERE id=:fence_turn" + condition + " FOR UPDATE"),
            {"fence_turn": fence.turn_id, **parameters},
        ).mappings().first()
        if row is None:
            fence.revoke()
            raise LostTurnClaimError(fence.turn_id)
        return fence

    def _row(self, turn_id: str) -> dict[str, Any] | None:
        with self._engine.connect() as c:
            row = c.execute(text("SELECT * FROM nlp_turns WHERE id=:id"), {"id": turn_id}).mappings().first()
            return dict(row) if row else None

    @staticmethod
    def _admission_limit_code(error: DBAPIError) -> str | None:
        original_args = getattr(error.orig, "args", ())
        if len(original_args) < 2 or original_args[0] != 1644:
            return None
        code = str(original_args[1])
        if code == "user_active_limit_reached":
            # Older migrations used an internal counter name as the public
            # problem code. Preserve compatibility while exposing the stable
            # T07 HTTP contract.
            return AdmissionLimitError.USER_ACTIVE_LIMIT_REACHED
        if code in {
            AdmissionLimitError.QUEUE_CAPACITY_EXCEEDED,
            AdmissionLimitError.USER_ACTIVE_LIMIT_REACHED,
        }:
            return code
        return None

    def _record(self, row: dict[str, Any]) -> TurnRecord:
        state = self._json(row.get("learning_state_json") or {})
        from gateway.file_references import task_file_refs
        file_refs = task_file_refs(state.get("dispatch_task"))
        return TurnRecord(turn_id=row["id"], session_id=row["conversation_id"], workspace_id=row["workspace_id"], user_id=row["user_id"], status=TurnStatus(row["status"]), input_text=row["input_text"], file_refs=file_refs, learning_context=LearningContext.model_validate(state["context"]) if state.get("context") else None, learning_progress=LearningProgress.model_validate(state["progress"]) if state.get("progress") else None, exercise_state=ExerciseState.model_validate(state["exercise"]) if state.get("exercise") else None, final_text=row.get("result_text"), error_kind=row.get("error_kind"), error_message=row.get("error_message"), created_at=row["created_at"], started_at=row.get("started_at"), completed_at=row.get("completed_at"))

    @staticmethod
    def _ensure_conversation(
        connection: Connection,
        *,
        session_id: str,
        workspace_id: str,
        user_id: str,
        title: str,
    ) -> bool:
        existing = connection.execute(
            text(
                "SELECT workspace_id,owner_user_id FROM nlp_conversations "
                "WHERE id=:id FOR UPDATE"
            ),
            {"id": session_id},
        ).mappings().first()
        if existing is not None and (
            existing["workspace_id"] != workspace_id
            or existing["owner_user_id"] != user_id
        ):
            raise PermissionError("conversation belongs to another principal")
        connection.execute(
            text(
                "INSERT INTO nlp_conversations(id,workspace_id,owner_user_id,title,status) "
                "VALUES(:id,:workspace,:user,:title,'active') "
                "ON DUPLICATE KEY UPDATE id=VALUES(id)"
            ),
            {
                "id": session_id,
                "workspace": workspace_id,
                "user": user_id,
                "title": title[:255],
            },
        )
        identity = connection.execute(
            text(
                "SELECT workspace_id,owner_user_id FROM nlp_conversations "
                "WHERE id=:id"
            ),
            {"id": session_id},
        ).mappings().one()
        if identity["workspace_id"] != workspace_id or identity["owner_user_id"] != user_id:
            raise PermissionError("conversation identity does not match the current session")
        return existing is None

    @staticmethod
    def _reserve_model_quota(
        connection: Connection,
        *,
        reservation_id: str,
        turn_id: str,
        user_id: str,
        workspace_id: str,
        reserved_tokens: int,
        model_profile: str | None,
        default_quota_tokens: int | None,
    ) -> None:
        estimate = max(0, int(reserved_tokens))
        existing = connection.execute(
            text(
                "SELECT id,status FROM nlp_model_quota_reservations "
                "WHERE turn_id=:turn FOR UPDATE"
            ),
            {"turn": turn_id},
        ).mappings().first()
        if existing is not None and str(existing["id"]) != reservation_id:
            raise RuntimeError("a Turn cannot switch its model quota reservation")
        if existing is not None and existing["status"] == "reserved":
            return
        connection.execute(
            text(
                "INSERT INTO nlp_model_quota_accounts(user_id,token_limit,quota_tokens) "
                "VALUES(:user,:quota,:quota) ON DUPLICATE KEY UPDATE "
                "token_limit=COALESCE(token_limit,VALUES(token_limit)), "
                "quota_tokens=COALESCE(quota_tokens,VALUES(quota_tokens))"
            ),
            {"user": user_id, "quota": default_quota_tokens},
        )
        account = connection.execute(
            text(
                "SELECT COALESCE(token_limit,quota_tokens) AS token_limit,"
                "reserved_tokens,GREATEST(used_tokens,consumed_tokens) AS used_tokens "
                "FROM nlp_model_quota_accounts WHERE user_id=:user FOR UPDATE"
            ),
            {"user": user_id},
        ).mappings().one()
        quota = account["token_limit"]
        if quota is not None and (
            int(account["reserved_tokens"])
            + int(account["used_tokens"])
            + estimate
            > int(quota)
        ):
            raise AdmissionLimitError(AdmissionLimitError.MODEL_QUOTA_EXCEEDED)
        if existing is not None:
            connection.execute(
                text(
                    "UPDATE nlp_model_quota_accounts SET reserved_tokens=reserved_tokens+:tokens, "
                    "updated_at=UTC_TIMESTAMP(6) WHERE user_id=:user"
                ),
                {"tokens": estimate, "user": user_id},
            )
            connection.execute(
                text(
                    "UPDATE nlp_model_quota_reservations SET reserved_tokens=:tokens, "
                    "model_profile=COALESCE(:profile,model_profile),settled_tokens=0,"
                    "status='reserved',expires_at=DATE_ADD(UTC_TIMESTAMP(6),INTERVAL 1 DAY),"
                    "finalized_at=NULL WHERE id=:id"
                ),
                {"tokens": estimate, "profile": model_profile, "id": reservation_id},
            )
            return
        connection.execute(
            text(
                "UPDATE nlp_model_quota_accounts SET reserved_tokens=reserved_tokens+:tokens, "
                "updated_at=UTC_TIMESTAMP(6) WHERE user_id=:user"
            ),
            {"tokens": estimate, "user": user_id},
        )
        connection.execute(
            text(
                "INSERT INTO nlp_model_quota_reservations "
                "(id,user_id,workspace_id,turn_id,model_profile,reserved_tokens,expires_at,status) "
                "VALUES(:id,:user,:workspace,:turn,:profile,:tokens,"
                "DATE_ADD(UTC_TIMESTAMP(6),INTERVAL 1 DAY),'reserved')"
            ),
            {
                "id": reservation_id,
                "user": user_id,
                "workspace": workspace_id,
                "turn": turn_id,
                "profile": model_profile,
                "tokens": estimate,
            },
        )

    @staticmethod
    def _lock_turn_capacity(connection: Connection) -> None:
        connection.execute(
            text(
                "SELECT scope_key FROM nlp_runtime_capacity "
                "WHERE scope_key='global:turns' FOR UPDATE"
            )
        ).scalar_one()

    def create_turn(
        self,
        *,
        turn_id: str,
        session_id: str,
        workspace_id: str,
        user_id: str,
        input_text: str,
        idempotency_key: str | None,
        learning_context=None,
        learning_progress=None,
        exercise_state=None,
        dispatch_payload: str | None = None,
        persisted_task: str | None = None,
        quota_reservation_id: str | None = None,
        reserved_tokens: int = 0,
        model_profile: str | None = None,
        quota_admission: AdmitTurn | None = None,
        quota_role_codes: tuple[str, ...] = (),
        quota_classroom_ids: tuple[str, ...] = (),
        **_: Any,
    ) -> tuple[TurnRecord, bool]:
        quota_service = getattr(self, "quota_service", None)

        def create_once() -> tuple[TurnRecord | None, bool]:
            with self._runtime_begin() as c:
                created_conversation = self._ensure_conversation(
                    c,
                    session_id=session_id,
                    workspace_id=workspace_id,
                    user_id=user_id,
                    title=input_text,
                )
                if idempotency_key:
                    old = c.execute(text("SELECT * FROM nlp_turns WHERE user_id=:u AND conversation_id=:s AND idempotency_key=:k"), {"u": user_id, "s": session_id, "k": idempotency_key}).mappings().first()
                    if old:
                        if (
                            old["status"] == "failed"
                            and old.get("error_kind") == "dispatch_failed"
                            and quota_service is not None
                            and quota_admission is not None
                        ):
                            quota_service.admit_in_transaction(
                                c,
                                quota_admission.model_copy(
                                    update={"turn_id": old["id"]}
                                ),
                                role_codes=quota_role_codes,
                                classroom_ids=quota_classroom_ids,
                            )
                        return self._record(dict(old)), True
                if quota_service is not None and quota_admission is not None:
                    quota_service.admit_in_transaction(
                        c,
                        quota_admission,
                        role_codes=quota_role_codes,
                        classroom_ids=quota_classroom_ids,
                    )
                active = c.execute(text("SELECT id FROM nlp_turns WHERE conversation_id=:session AND status IN ('accepted','running') ORDER BY created_at DESC LIMIT 1 FOR UPDATE"), {"session": session_id}).mappings().first()
                if active is not None:
                    raise TurnConflictError(str(active["id"]))
                reservation_identity = quota_reservation_id or str(uuid.uuid4())
                self._lock_turn_capacity(c)
                self._reserve_model_quota(c, reservation_id=reservation_identity, turn_id=turn_id,
                    user_id=user_id, workspace_id=workspace_id, reserved_tokens=reserved_tokens,
                    model_profile=model_profile, default_quota_tokens=getattr(self, "_test_model_quota_tokens", None))
                state = {"context": learning_context.model_dump(mode="json") if learning_context else None, "progress": learning_progress.model_dump(mode="json") if learning_progress else None, "exercise": exercise_state.model_dump(mode="json") if exercise_state else None}
                state["dispatch_task"] = persisted_task or dispatch_payload
                state_json = json.dumps(state, ensure_ascii=False)
                storage = SyncStorageQuota(c, owner_user_id=user_id)
                storage_reservation = storage.reserve(
                    StorageBucket.CORE,
                    len(input_text.encode("utf-8")) * 2
                    + len(state_json.encode("utf-8"))
                    + len(input_text.encode("utf-8"))
                    + 1024,
                    resource_type="turn",
                    resource_key=turn_id,
                )
                try:
                    c.execute(text("INSERT INTO nlp_turns(id,conversation_id,workspace_id,user_id,status,input_text,learning_state_json,idempotency_key,quota_reservation_id) VALUES(:id,:s,:w,:u,'accepted',:input,:state,:key,:reservation)"), {"id": turn_id, "s": session_id, "w": workspace_id, "u": user_id, "input": input_text, "state": state_json, "key": idempotency_key, "reservation": reservation_identity})
                except DBAPIError as error:
                    code = self._admission_limit_code(error)
                    if code is None:
                        raise
                    raise AdmissionLimitError(code) from error
                message_sequence = int(
                    c.execute(
                        text("SELECT COALESCE(MAX(sequence),0)+1 FROM nlp_conversation_messages WHERE conversation_id=:session"),
                        {"session": session_id},
                    ).scalar_one()
                )
                c.execute(
                    text(
                        "INSERT INTO nlp_conversation_messages(id,conversation_id,turn_id,sequence,role,content) "
                        "VALUES(UUID(),:session,:turn,:sequence,'user',:content)"
                    ),
                    {"session": session_id, "turn": turn_id, "sequence": message_sequence, "content": input_text},
                )
                if dispatch_payload is not None:
                    c.execute(text("INSERT INTO nlp_outbox_messages(id,topic,payload_json,status) VALUES(UUID(),'turn.dispatch',:payload,'pending')"), {"payload": json.dumps({"turn_id": turn_id, "task": dispatch_payload})})
                # First-time account reconciliation already saw the conversation, but
                # the turn and its user message were both inserted after reservation.
                actual_bytes = int(c.execute(text(
                    "SELECT OCTET_LENGTH(t.input_text) + COALESCE(OCTET_LENGTH(CAST(t.learning_state_json AS CHAR)),0) "
                    "+ OCTET_LENGTH(m.content) FROM nlp_turns t "
                    "JOIN nlp_conversation_messages m ON m.conversation_id=t.conversation_id AND m.sequence=:seq "
                    "WHERE t.id=:id"
                ), {"id": turn_id, "seq": message_sequence}).scalar_one())
                if created_conversation and not storage.initialized_account:
                    actual_bytes += len(session_id.encode("utf-8")) + len(input_text[:255].encode("utf-8"))
                storage.finalize(storage_reservation, actual_bytes=actual_bytes, reconcile=False)
            return None, False

        existing_record, duplicate = retry_mysql_transaction(create_once)
        if duplicate:
            return existing_record, True  # type: ignore[return-value]
        record = self._record(self._row(turn_id) or {})
        if quota_service is not None and quota_admission is not None:
            quota_service.notify_reservation(
                quota_service.reservation_id_for_turn(turn_id)
            )
        return record, False

    def update_turn(self, turn_id: str, status: TurnStatus, *, final_text=None, error_kind=None, error_message=None, exercise_state=None, dispatch_payload: str | None = None, expected_claim_generation: int | None = None, quota_reservation_id: str | None = None, reserved_tokens: int = 0, model_profile: str | None = None) -> TurnRecord:
        terminal = status in {TurnStatus.COMPLETED, TurnStatus.FAILED, TurnStatus.CANCELLED, TurnStatus.INTERRUPTED}
        preserve_terminal = False
        with self._runtime_begin() as c:
            fence = self._lock_turn_for_write(c, turn_id)
            current = c.execute(
                text("SELECT user_id,result_text,error_message,status,error_kind,claim_generation,learning_state_json FROM nlp_turns WHERE id=:id FOR UPDATE"),
                {"id": turn_id},
            ).mappings().first()
            if current is None:
                raise KeyError(turn_id)
            if (
                expected_claim_generation is not None
                and int(current["claim_generation"]) != expected_claim_generation
            ):
                raise TurnClaimMismatchError(turn_id)
            retrying_dispatch_failure = (
                current["status"] == TurnStatus.FAILED.value
                and current["error_kind"] == "dispatch_failed"
                and status == TurnStatus.ACCEPTED
            )
            if (
                current["status"] in {"completed", "failed", "cancelled", "interrupted"}
                and not retrying_dispatch_failure
            ):
                preserve_terminal = True
            storage = None
            if not preserve_terminal:
                stored_error = (error_message or "")[:1000] or None
                old_result_size = len((current["result_text"] or "").encode("utf-8")) + len((current["error_message"] or "").encode("utf-8"))
                new_result_size = len((final_text or "").encode("utf-8")) + len((stored_error or "").encode("utf-8"))
                result_delta = new_result_size - old_result_size
                if result_delta or dispatch_payload is not None:
                    storage = SyncStorageQuota(c, owner_user_id=str(current["user_id"]))
                    storage.begin_core_change()
                if retrying_dispatch_failure:
                    self._lock_turn_capacity(c)
                    identity = c.execute(text("SELECT workspace_id,quota_reservation_id FROM nlp_turns WHERE id=:id"), {"id": turn_id}).mappings().one()
                    quota_reservation_id = quota_reservation_id or identity["quota_reservation_id"]
                    if quota_reservation_id:
                        self._reserve_model_quota(c, reservation_id=quota_reservation_id, turn_id=turn_id,
                            user_id=str(current["user_id"]), workspace_id=str(identity["workspace_id"]), reserved_tokens=reserved_tokens,
                            model_profile=model_profile, default_quota_tokens=getattr(self, "_test_model_quota_tokens", None))
                condition, fence_parameters = self._fence_condition(fence)
                updated = c.execute(text("UPDATE nlp_turns SET status=:status,result_text=:result,error_kind=:kind,error_message=:message,quota_reservation_id=COALESCE(:reservation,quota_reservation_id),started_at=CASE WHEN :running='running' THEN COALESCE(started_at,UTC_TIMESTAMP(6)) ELSE started_at END,completed_at=CASE WHEN :terminal=1 THEN UTC_TIMESTAMP(6) ELSE completed_at END WHERE id=:id" + condition), {"status": status.value, "result": final_text, "kind": error_kind, "message": stored_error, "running": status.value, "terminal": int(terminal), "id": turn_id, "reservation": quota_reservation_id, **fence_parameters})
                if fence is not None and updated.rowcount != 1:
                    fence.revoke()
                    raise LostTurnClaimError(turn_id)
            if not preserve_terminal and dispatch_payload is not None:
                state_size = text("SELECT COALESCE(OCTET_LENGTH(CAST(learning_state_json AS CHAR)),0) FROM nlp_turns WHERE id=:id")
                old_state_size = int(c.execute(state_size, {"id": turn_id}).scalar_one())
                state = self._json(current["learning_state_json"] or {})
                state["dispatch_task"] = dispatch_payload
                c.execute(text("UPDATE nlp_turns SET learning_state_json=:state WHERE id=:id"),
                          {"state": json.dumps(state, ensure_ascii=False), "id": turn_id})
                result_delta += int(c.execute(state_size, {"id": turn_id}).scalar_one()) - old_state_size
                c.execute(text("INSERT INTO nlp_outbox_messages(id,topic,payload_json,status) VALUES(UUID(),'turn.dispatch',:payload,'pending')"), {"payload": json.dumps({"turn_id": turn_id, "task": dispatch_payload})})
            if storage is not None:
                storage.settle_core_change(result_delta, resource_type="turn_result", resource_key=turn_id)
            if terminal and not preserve_terminal:
                finish_turn(c, turn_id=turn_id, status=status.value, final_text=final_text,
                            state=self._json(current["learning_state_json"] or {}))
                if status == TurnStatus.COMPLETED:
                    self.ensure_event(turn_id=turn_id, session_id="", event_type=GatewayEventType.MESSAGE_COMPLETED,
                        payload={"content": final_text or ""}, expected_claim_generation=expected_claim_generation, _connection=c)
                    event_type = GatewayEventType.TURN_COMPLETED
                    event_payload = {"status": status.value, "content": final_text or ""}
                elif status == TurnStatus.CANCELLED:
                    event_type = GatewayEventType.TURN_CANCELLED
                    event_payload = {"status": status.value}
                else:
                    event_type = GatewayEventType.TURN_FAILED
                    event_payload = {"status": status.value, "error_kind": error_kind or "turn_failed", "message": stored_error or ""}
                self.ensure_event(turn_id=turn_id, session_id="", event_type=event_type,
                    payload=event_payload, expected_claim_generation=expected_claim_generation, _connection=c)
        row = self._row(turn_id)
        if row is None:
            raise KeyError(turn_id)
        return self._record(row)

    def get_turn_task(self, turn_id: str) -> str | None:
        row = self._row(turn_id)
        return self._json(row.get("learning_state_json") or {}).get("dispatch_task") if row else None

    def get_turn(self, turn_id: str) -> TurnRecord | None:
        row = self._row(turn_id)
        return self._record(row) if row else None

    def cancellation_requested(self, turn_id: str) -> bool:
        with self._engine.connect() as c:
            return c.execute(text("SELECT turn_id FROM nlp_turn_cancellations WHERE turn_id=:id"), {"id": turn_id}).first() is not None

    def request_turn_cancellation(self, **kwargs):
        return retry_mysql_transaction(lambda: self._request_turn_cancellation_once(**kwargs))

    def _request_turn_cancellation_once(
        self, *, turn_id: str, requested_by: str, reason: str = "user_requested"
    ) -> TurnRecord | None:
        """Record cancellation in MySQL before any transport-level signal."""
        with self._runtime_begin() as c:
            row = c.execute(
                text("SELECT * FROM nlp_turns WHERE id=:id FOR UPDATE"),
                {"id": turn_id},
            ).mappings().first()
            if row is None:
                return None
            if row["status"] not in {"accepted", "running"}:
                # Web may have observed running before waiting for this lock.
                # Preserve the winner of the terminal/cancel race.
                return self._record(dict(row))
            c.execute(
                text(
                    "INSERT INTO nlp_turn_cancellations(turn_id,requested_by,reason) "
                    "VALUES(:turn_id,:requested_by,:reason) "
                    "ON DUPLICATE KEY UPDATE turn_id=VALUES(turn_id)"
                ),
                {
                    "turn_id": turn_id,
                    "requested_by": requested_by,
                    "reason": reason[:500],
                },
            )
            if row["status"] in {"accepted", "running"}:
                finish_turn(c, turn_id=turn_id, status="cancelled", final_text=row.get("result_text"), state=row.get("learning_state_json"))
                c.execute(
                    text(
                        "UPDATE nlp_turns SET status='cancelled', "
                        "completed_at=UTC_TIMESTAMP(6) WHERE id=:id"
                    ),
                    {"id": turn_id},
                )
                self.ensure_event(turn_id=turn_id, session_id="", event_type=GatewayEventType.TURN_CANCELLED, payload={"status": "cancelled"}, _connection=c)
        return self.get_turn(turn_id)

    def active_turn_for_session(self, session_id: str, *, exclude_turn_id: str | None = None) -> TurnRecord | None:
        with self._engine.connect() as c:
            row = c.execute(text("SELECT * FROM nlp_turns WHERE conversation_id=:s AND status IN ('accepted','running') AND (:exclude IS NULL OR id<>:exclude) ORDER BY created_at DESC LIMIT 1"), {"s": session_id, "exclude": exclude_turn_id}).mappings().first()
        return self._record(dict(row)) if row else None

    def turn_for_idempotency(self, *, user_id: str, session_id: str, idempotency_key: str) -> TurnRecord | None:
        with self._engine.connect() as c:
            row = c.execute(text("SELECT * FROM nlp_turns WHERE user_id=:u AND conversation_id=:s AND idempotency_key=:k"), {"u": user_id, "s": session_id, "k": idempotency_key}).mappings().first()
        return self._record(dict(row)) if row else None

    def quota_reservation_for_turn(self, turn_id: str) -> str | None:
        with self._engine.connect() as c:
            value = c.execute(
                text("SELECT quota_reservation_id FROM nlp_turns WHERE id=:id"),
                {"id": turn_id},
            ).scalar_one_or_none()
        return str(value) if value else None

    def append_event(self, *, turn_id: str, session_id: str, event_type: GatewayEventType, payload=None, expected_claim_generation: int | None = None, _connection: Connection | None = None) -> GatewayEvent:
        payload_json = json.dumps(payload or {}, ensure_ascii=False)
        with (self._runtime_begin() if _connection is None else nullcontext(_connection)) as c:
            terminal_event = event_type in {GatewayEventType.TURN_COMPLETED, GatewayEventType.MESSAGE_COMPLETED, GatewayEventType.TURN_FAILED, GatewayEventType.TURN_CANCELLED}
            fence = self._lock_turn_for_write(c, turn_id, terminal_event=terminal_event)
            current_generation = c.execute(
                text("SELECT claim_generation FROM nlp_turns WHERE id=:id FOR UPDATE"),
                {"id": turn_id},
            ).scalar_one_or_none()
            if current_generation is None:
                raise KeyError(turn_id)
            current_generation = int(current_generation)
            if (
                expected_claim_generation is not None
                and int(current_generation) != expected_claim_generation
            ):
                raise TurnClaimMismatchError(turn_id)
            current_user_id = c.execute(
                text("SELECT user_id FROM nlp_turns WHERE id=:id FOR UPDATE"),
                {"id": turn_id},
            ).scalar_one()
            storage = SyncStorageQuota(c, owner_user_id=str(current_user_id))
            storage_reservation = storage.reserve(
                StorageBucket.CORE,
                len(payload_json.encode("utf-8")) + 256,
                resource_type="turn_event",
                resource_key=f"{turn_id}:{event_type.value}",
            )
            sequence = int(c.execute(text("SELECT COALESCE(MAX(sequence),0)+1 FROM nlp_turn_events WHERE turn_id=:id"), {"id": turn_id}).scalar_one())
            event_id = str(uuid.uuid4())
            condition, parameters = self._fence_condition(fence, terminal_event=terminal_event)
            inserted = c.execute(text("INSERT INTO nlp_turn_events(id,turn_id,sequence,claim_generation,event_type,payload_json) SELECT :event,id,:seq,claim_generation,:type,:payload FROM nlp_turns WHERE id=:turn" + condition), {"event": event_id, "turn": turn_id, "seq": sequence, "type": event_type.value, "payload": payload_json, **parameters})
            if fence is not None and inserted.rowcount != 1:
                fence.revoke()
                raise LostTurnClaimError(turn_id)
            # Only this immutable event was added. Settle its measured MySQL
            # JSON bytes instead of rescanning the user's entire history under
            # the global reset fence for every streamed fragment. reserve()
            # still reconciles an uninitialized ledger before the insertion.
            actual_bytes = int(c.execute(
                text("SELECT OCTET_LENGTH(CAST(payload_json AS CHAR)) FROM nlp_turn_events WHERE id=:id"),
                {"id": event_id},
            ).scalar_one())
            storage.finalize(storage_reservation, actual_bytes=actual_bytes, reconcile=False)
        return GatewayEvent(event_id=event_id, turn_id=turn_id, session_id=session_id, sequence=sequence, type=event_type, payload=payload or {})

    def events_after(self, turn_id: str, *, after_sequence: int = 0, limit: int = 500) -> list[GatewayEvent]:
        with self._engine.connect() as c:
            rows = c.execute(text("SELECT e.*, t.conversation_id FROM nlp_turn_events e JOIN nlp_turns t ON t.id=e.turn_id WHERE e.turn_id=:id AND e.sequence>:after ORDER BY e.sequence LIMIT :limit"), {"id": turn_id, "after": max(0, after_sequence), "limit": min(max(1, limit), 2000)}).mappings().all()
        return [GatewayEvent(event_id=r["id"], turn_id=turn_id, session_id=r["conversation_id"], sequence=r["sequence"], type=GatewayEventType(r["event_type"]), created_at=r["created_at"], payload=self._json(r["payload_json"])) for r in rows]

    def ensure_event(self, *, turn_id: str, session_id: str, event_type: GatewayEventType, payload=None, expected_claim_generation: int | None = None, _connection: Connection | None = None) -> GatewayEvent:
        # Serialize lookup and insertion on the Turn row, using the caller's
        # transaction when cancellation already holds it. A separate connection
        # would deadlock or lose atomicity; paginated replay is not an existence
        # check, especially for long streams.
        with (self._runtime_begin() if _connection is None else nullcontext(_connection)) as c:
            terminal_event = event_type in {
                GatewayEventType.TURN_COMPLETED, GatewayEventType.MESSAGE_COMPLETED,
                GatewayEventType.TURN_FAILED, GatewayEventType.TURN_CANCELLED,
            }
            self._lock_turn_for_write(c, turn_id, terminal_event=terminal_event)
            turn = c.execute(text(
                "SELECT claim_generation,conversation_id FROM nlp_turns WHERE id=:id FOR UPDATE"
            ), {"id": turn_id}).mappings().first()
            if turn is None:
                raise KeyError(turn_id)
            if expected_claim_generation is not None and int(turn["claim_generation"]) != expected_claim_generation:
                raise TurnClaimMismatchError(turn_id)
            existing = c.execute(text(
                "SELECT id,sequence,created_at,payload_json FROM nlp_turn_events "
                "WHERE turn_id=:turn AND event_type=:type ORDER BY sequence LIMIT 1 FOR UPDATE"
            ), {"turn": turn_id, "type": event_type.value}).mappings().first()
            if existing is not None:
                return GatewayEvent(
                    event_id=existing["id"], turn_id=turn_id,
                    session_id=turn["conversation_id"], sequence=existing["sequence"],
                    created_at=existing["created_at"], type=event_type,
                    payload=self._json(existing["payload_json"]),
                )
            return self.append_event(
                turn_id=turn_id, session_id=turn["conversation_id"],
                event_type=event_type, payload=payload,
                expected_claim_generation=expected_claim_generation, _connection=c,
            )

    def list_turns(self, session_id: str, *, limit: int = 100) -> list[TurnRecord]:
        with self._engine.connect() as c:
            rows = c.execute(text("SELECT * FROM nlp_turns WHERE conversation_id=:s ORDER BY created_at DESC LIMIT :limit"), {"s": session_id, "limit": min(max(1, limit), 500)}).mappings().all()
            active_queued = c.execute(
                text(
                    "SELECT id,ROW_NUMBER() OVER (ORDER BY created_at,id) AS position, "
                    "TIMESTAMPDIFF(SECOND,created_at,UTC_TIMESTAMP(6)) AS waited_s "
                    "FROM nlp_turns WHERE status='accepted'"
                )
            ).mappings().all()
        queue_by_id = {
            str(row["id"]): {
                "queue_position": int(row["position"]),
                "waited_s": max(0, int(row["waited_s"])),
            }
            for row in active_queued
        }
        result = []
        for row in rows:
            record = self._record(dict(row))
            queue_state = queue_by_id.get(record.turn_id)
            result.append(
                record.model_copy(update=queue_state) if queue_state else record
            )
        return result

    @staticmethod
    def _analytics_statement(sql: str, *, workspace_id: str | None,
                             analytics_student_ids: set[str] | None,
                             workspace_column: str, user_column: str):
        """Scope aggregation before reading rows, including before LIMITs."""
        if workspace_id is None and analytics_student_ids is None:
            raise ValueError("analytics requires an explicit workspace or student scope")
        scope = f"{workspace_column}=:w" if workspace_id is not None else "1=1"
        if analytics_student_ids is not None:
            scope += f" AND {user_column} IN :analytics_student_ids"
        statement = text(sql.replace("__analytics_scope__", scope))
        if analytics_student_ids is not None:
            statement = statement.bindparams(bindparam(
                "analytics_student_ids", sorted(analytics_student_ids), expanding=True
            ))
        return statement

    def question_activity(self, **options):
        from gateway.question_activity import read_question_activity
        return read_question_activity(self._engine, **options)

    def teacher_analytics_scope(self, teacher_user_id: str, *, classroom_id: str | None = None, all_classrooms: bool = False) -> dict[str, Any]:
        """Read active class assignments rather than trusting a client roster."""
        with self._engine.connect() as connection:
            classrooms = set(connection.execute(text(
                "SELECT c.id FROM nlp_classrooms c JOIN nlp_classroom_members m ON m.classroom_id=c.id "
                "WHERE c.status='active' AND m.user_id=:teacher AND m.member_role='teacher' AND m.status='active'"
            ), {"teacher": teacher_user_id}).scalars())
            if all_classrooms:
                classrooms = set(connection.execute(text("SELECT id FROM nlp_classrooms WHERE status='active'")).scalars())
            if classroom_id:
                if classroom_id not in classrooms:
                    raise ValueError("classroom is outside the authorized teaching scope")
                classrooms = {classroom_id}
            students: set[str] = set()
            if classrooms:
                rows = connection.execute(text(
                    "SELECT DISTINCT u.id FROM nlp_classroom_members m "
                    "JOIN nlp_users u ON u.id=m.user_id "
                    "JOIN nlp_user_roles ur ON ur.user_id=u.id "
                    "JOIN nlp_roles r ON r.id=ur.role_id "
                    "WHERE m.classroom_id IN :classrooms AND m.member_role='student' AND m.status='active' "
                    "AND u.status='active' AND u.deleted_at IS NULL AND r.code='student' AND r.status='active' "
                    "AND (ur.expires_at IS NULL OR ur.expires_at>UTC_TIMESTAMP())"
                ).bindparams(bindparam("classrooms", expanding=True)), {"classrooms": sorted(classrooms)}).scalars()
                students = {str(value) for value in rows}
        return {"student_user_ids": students, "classroom_count": len(classrooms)}

    def list_question_turns(self, *, workspace_id: str | None, since: str, timezone_name: str = "UTC",
                            analytics_student_ids: set[str] | None = None) -> list[dict[str, Any]]:
        """Teacher read model: structured question rows for analytics.

        Deliberately omits ``input_text`` so teacher analytics can only report
        aggregates, never the raw student question text.  The time window is the
        only bound: aggregation must reflect every turn, not a sampled prefix.
        """
        with self._engine.connect() as c:
            rows = c.execute(
                self._analytics_statement(
                    "SELECT conversation_id,user_id,error_kind,created_at,learning_state_json "
                    "FROM nlp_turns WHERE __analytics_scope__ AND created_at>=:since "
                    "ORDER BY created_at",
                    workspace_id=workspace_id, analytics_student_ids=analytics_student_ids,
                    workspace_column="workspace_id", user_column="user_id",
                ),
                {"w": workspace_id, "since": since},
            ).mappings().all()
            user_ids = sorted({str(row["user_id"]) for row in rows if row["user_id"]})
            profiles: dict[str, dict[str, Any]] = {}
            if user_ids:
                profile_rows = c.execute(
                    text(
                        "SELECT u.id AS user_id,u.username,u.display_name,r.code AS role_code "
                        "FROM nlp_users u "
                        "LEFT JOIN nlp_user_roles ur ON ur.user_id=u.id "
                        "AND (ur.expires_at IS NULL OR ur.expires_at>UTC_TIMESTAMP()) "
                        "LEFT JOIN nlp_roles r ON r.id=ur.role_id AND r.status='active' "
                        "WHERE u.id IN :user_ids AND u.status='active' AND u.deleted_at IS NULL"
                    ).bindparams(bindparam("user_ids", expanding=True)),
                    {"user_ids": user_ids},
                ).mappings().all()
                for profile in profile_rows:
                    item = profiles.setdefault(
                        str(profile["user_id"]),
                        {
                            "display_name": profile["display_name"],
                            "username": profile["username"],
                            "role_codes": [],
                        },
                    )
                    if profile["role_code"]:
                        item["role_codes"].append(str(profile["role_code"]))
                for item in profiles.values():
                    item["role_codes"] = sorted(set(item["role_codes"]))
        result: list[dict[str, Any]] = []
        for row in rows:
            context = (self._json(row["learning_state_json"] or {}) or {}).get("context") or {}
            created = row["created_at"]
            day, hour, weekday = localize_turn_time(created, timezone_name)
            profile = profiles.get(str(row["user_id"]), {})
            result.append(
                {
                    "session_id": row["conversation_id"],
                    "user_id": row["user_id"],
                    "display_name": profile.get("display_name"),
                    "username": profile.get("username"),
                    "role_codes": profile.get("role_codes", []),
                    "has_error": bool(row["error_kind"]),
                    "topic_id": context.get("topic_id"),
                    "level": context.get("level"),
                    "mode": context.get("mode"),
                    "day": day,
                    "hour": hour,
                    "weekday": weekday,
                }
            )
        return result

    def list_active_user_ids(self) -> set[str]:
        with self._engine.connect() as connection:
            return {str(value) for value in connection.execute(text(
                "SELECT id FROM nlp_users WHERE status='active' AND deleted_at IS NULL"
            )).scalars()}

    def list_student_user_ids(self) -> set[str]:
        """Return active users with a currently effective student role."""
        with self._engine.connect() as c:
            rows = c.execute(
                text(
                    "SELECT DISTINCT u.id "
                    "FROM nlp_users u "
                    "JOIN nlp_user_roles ur ON ur.user_id=u.id "
                    "JOIN nlp_roles r ON r.id=ur.role_id "
                    "WHERE u.status='active' AND u.deleted_at IS NULL "
                    "AND r.code='student' AND r.status='active' "
                    "AND (ur.expires_at IS NULL OR ur.expires_at>UTC_TIMESTAMP())"
                )
            ).all()
        return {str(row[0]) for row in rows}

    def exercise_evidence_stats(self, *, workspace_id: str | None, since: str, until: str | None = None,
                                limit: int = 10_000, analytics_student_ids: set[str] | None = None) -> tuple[list[dict[str, Any]], bool]:
        """Teacher read model: one row per graded exercise item with topic/knowledge-point refs.

        Returns ``(rows, truncated)``; ``truncated`` is True when more than
        ``limit`` rows matched and only the newest ``limit`` are returned.
        """
        cap = min(max(1, limit), 10_000)
        with self._engine.connect() as c:
            rows = c.execute(
                self._analytics_statement(
                    "SELECT e.normalized_score,e.passed,e.blueprint_snapshot_json,q.id AS question_id,q.question,s.user_id,s.topic_id,s.mode,s.completed_at "
                    "FROM nlp_learning_evidence e "
                    "JOIN nlp_exercise_questions q ON q.id=e.exercise_question_id "
                    "JOIN nlp_exercise_sessions s ON s.id=e.exercise_session_id "
                    "JOIN nlp_users u ON u.id=s.user_id AND u.status='active' AND u.deleted_at IS NULL "
                    "WHERE __analytics_scope__ AND s.completed_at>=:since AND (:until IS NULL OR s.completed_at<:until) "
                    "AND EXISTS (SELECT 1 FROM nlp_user_roles ur "
                    "JOIN nlp_roles r ON r.id=ur.role_id "
                    "WHERE ur.user_id=s.user_id AND r.code='student' AND r.status='active' "
                    "AND (ur.expires_at IS NULL OR ur.expires_at>UTC_TIMESTAMP())) "
                    "ORDER BY s.completed_at DESC LIMIT :limit",
                    workspace_id=workspace_id, analytics_student_ids=analytics_student_ids,
                    workspace_column="s.workspace_id", user_column="s.user_id",
                ),
                {"w": workspace_id, "since": since, "until": until, "limit": cap + 1},
            ).mappings().all()
        truncated = len(rows) > cap
        rows = rows[:cap]
        result: list[dict[str, Any]] = []
        for row in rows:
            blueprint = self._json(row["blueprint_snapshot_json"] or {})
            result.append(
                {
                    "user_id": row["user_id"],
                    "topic_id": row["topic_id"],
                    "mode": row["mode"],
                    "question_id": row["question_id"],
                    "question": row["question"],
                    "knowledge_point_ids": knowledge_point_ids(blueprint),
                    "score": int(row["normalized_score"]),
                    "passed": bool(row["passed"]),
                    "completed_at": row["completed_at"],
                }
            )
        return result, truncated

    def exercise_criterion_stats(self, *, workspace_id: str | None, since: str, until: str | None = None,
                                 limit: int = 20_000, analytics_student_ids: set[str] | None = None) -> tuple[list[dict[str, Any]], bool]:
        """Teacher read model: per-attempt rubric matches for criterion hit-rate aggregation.

        Returns ``(rows, truncated)``; ``truncated`` is True when more than
        ``limit`` rows matched and only the newest ``limit`` are returned.
        """
        cap = min(max(1, limit), 50_000)
        with self._engine.connect() as c:
            rows = c.execute(
                self._analytics_statement(
                    "SELECT a.rubric_matches_json,s.user_id,s.topic_id,s.blueprint_snapshot_json,s.completed_at "
                    "FROM nlp_exercise_attempts a "
                    "JOIN nlp_exercise_questions q ON q.id=a.exercise_question_id "
                    "JOIN nlp_exercise_sessions s ON s.id=q.exercise_session_id "
                    "JOIN nlp_users u ON u.id=s.user_id AND u.status='active' AND u.deleted_at IS NULL "
                    "WHERE __analytics_scope__ AND s.completed_at>=:since AND (:until IS NULL OR s.completed_at<:until) "
                    "AND EXISTS (SELECT 1 FROM nlp_user_roles ur "
                    "JOIN nlp_roles r ON r.id=ur.role_id "
                    "WHERE ur.user_id=s.user_id AND r.code='student' AND r.status='active' "
                    "AND (ur.expires_at IS NULL OR ur.expires_at>UTC_TIMESTAMP())) "
                    "ORDER BY s.completed_at DESC LIMIT :limit",
                    workspace_id=workspace_id, analytics_student_ids=analytics_student_ids,
                    workspace_column="s.workspace_id", user_column="s.user_id",
                ),
                {"w": workspace_id, "since": since, "until": until, "limit": cap + 1},
            ).mappings().all()
        truncated = len(rows) > cap
        rows = rows[:cap]
        result: list[dict[str, Any]] = []
        for row in rows:
            blueprint = self._json(row["blueprint_snapshot_json"] or {})
            matches = self._json(row["rubric_matches_json"] or {})
            result.append(
                {
                    "user_id": row["user_id"],
                    "topic_id": row["topic_id"],
                    "knowledge_point_ids": knowledge_point_ids(blueprint),
                    "matches": [m for m in matches if isinstance(m, dict)],
                    "completed_at": row["completed_at"],
                }
            )
        return result, truncated

    def guided_session_stats(self, *, workspace_id: str | None, since: str, limit: int = 10_000,
                             analytics_student_ids: set[str] | None = None) -> list[dict[str, Any]]:
        """Teacher read model: misconception counts per guided session (active + recent completed)."""
        with self._engine.connect() as c:
            rows = c.execute(
                self._analytics_statement(
                    "SELECT user_id,topic_id,state_json FROM nlp_guided_sessions s "
                    "JOIN nlp_users u ON u.id=s.user_id AND u.status='active' AND u.deleted_at IS NULL "
                    "WHERE __analytics_scope__ AND (completed_at>=:since OR completed_at IS NULL) "
                    "AND EXISTS (SELECT 1 FROM nlp_user_roles ur "
                    "JOIN nlp_roles r ON r.id=ur.role_id "
                    "WHERE ur.user_id=s.user_id AND r.code='student' AND r.status='active' "
                    "AND (ur.expires_at IS NULL OR ur.expires_at>UTC_TIMESTAMP())) "
                    "ORDER BY s.created_at DESC LIMIT :limit",
                    workspace_id=workspace_id, analytics_student_ids=analytics_student_ids,
                    workspace_column="workspace_id", user_column="s.user_id",
                ),
                {"w": workspace_id, "since": since, "limit": min(max(1, limit), 10_000)},
            ).mappings().all()
        result: list[dict[str, Any]] = []
        for row in rows:
            state = self._json(row["state_json"] or {}) or {}
            misconceptions = state.get("misconceptions") or []
            result.append(
                {
                    "user_id": row["user_id"],
                    "topic_id": row["topic_id"],
                    "misconception_count": len(misconceptions) if isinstance(misconceptions, list) else 0,
                }
            )
        return result

    def latest_learning_state(self, session_id: str):
        turns = [t for t in self.list_turns(session_id) if not (t.status == TurnStatus.FAILED and t.error_kind == "turn_conflict")]
        latest = turns[0] if turns else None
        return (latest.learning_context, latest.learning_progress, latest.exercise_state) if latest else (None, None, None)

    @staticmethod
    def _json(value: Any) -> Any:
        return value if isinstance(value, (dict, list)) else (json.loads(value) if value else {})

    def _guided(self, row: Any) -> dict[str, Any]:
        state = self._json(row["state_json"])
        return {"id": row["id"], "session_id": row["conversation_id"], "workspace_id": row["workspace_id"], "user_id": row["user_id"], "topic_id": row["topic_id"], "status": row["status"], "objective": row["objective"], "attempts": int(row["attempts"]), "guided_blueprint": self._json(row["blueprint_snapshot_json"]), "created_at": row["created_at"], "updated_at": row["updated_at"], "completed_at": row["completed_at"], **state}

    def active_guided_session(self, *, session_id: str, topic_id: str):
        with self._engine.connect() as c:
            row = c.execute(text("SELECT * FROM nlp_guided_sessions WHERE conversation_id=:s AND topic_id=:t AND status='active' ORDER BY created_at DESC LIMIT 1"), {"s": session_id, "t": topic_id}).mappings().first()
        return self._guided(row) if row else None

    def start_or_resume_guided_session(self, *, session_id: str, workspace_id: str, user_id: str, topic_id: str, first_message: str, guided_blueprint=None):
        with self._runtime_begin() as c:
            row = c.execute(text("SELECT * FROM nlp_guided_sessions WHERE conversation_id=:s AND topic_id=:t AND status='active' ORDER BY created_at DESC LIMIT 1 FOR UPDATE"), {"s": session_id, "t": topic_id}).mappings().first()
            if row:
                state = self._json(row["state_json"])
                state["learner_responses"] = [*state.get("learner_responses", []), first_message][:20]
                c.execute(text("UPDATE nlp_guided_sessions SET attempts=attempts+1,state_json=:state WHERE id=:id"), {"id": row["id"], "state": json.dumps(state, ensure_ascii=False)})
            else:
                record_id = str(uuid.uuid4())
                c.execute(text("INSERT INTO nlp_guided_sessions(id,conversation_id,workspace_id,user_id,topic_id,status,objective,attempts,state_json,blueprint_snapshot_json) VALUES(:id,:s,:w,:u,:t,'active',:objective,0,:state,:blueprint)"), {"id": record_id, "s": session_id, "w": workspace_id, "u": user_id, "t": topic_id, "objective": first_message, "state": json.dumps({"stage": "opening", "learner_responses": [], "known_concepts": [], "misconceptions": [], "last_question": ""}, ensure_ascii=False), "blueprint": json.dumps(guided_blueprint or {}, ensure_ascii=False)})
        return self.active_guided_session(session_id=session_id, topic_id=topic_id) or {}

    def advance_guided_session(self, guided_session_id: str, *, tutor_message: str, known_concepts: object = None, misconceptions: object = None, completed: bool = False):
        known = [str(item)[:300] for item in known_concepts if str(item).strip()][:30] if isinstance(known_concepts, list) else []
        mistakes = [str(item)[:300] for item in misconceptions if str(item).strip()][:20] if isinstance(misconceptions, list) else []
        with self._runtime_begin() as c:
            self._lock_turn_for_write(c)
            row = c.execute(text("SELECT state_json FROM nlp_guided_sessions WHERE id=:id AND status='active' FOR UPDATE"), {"id": guided_session_id}).mappings().first()
            if row is None: return None
            state = self._json(row["state_json"])
            state.update({"stage": "completed" if completed else "awaiting_learner_response", "known_concepts": known, "misconceptions": mistakes, "last_question": tutor_message[:2000]})
            c.execute(text("UPDATE nlp_guided_sessions SET status=:status,state_json=:state,completed_at=CASE WHEN :completed THEN UTC_TIMESTAMP(6) ELSE NULL END WHERE id=:id"), {"id": guided_session_id, "status": "completed" if completed else "active", "state": json.dumps(state, ensure_ascii=False), "completed": completed})
            self._lock_turn_for_write(c)
    def update_turn_guided_status(self, turn_id: str, *, status: str) -> None:
        with self._runtime_begin() as c:
            self._lock_turn_for_write(c, turn_id)
            turn = c.execute(text("SELECT user_id FROM nlp_turns WHERE id=:id FOR UPDATE"), {"id": turn_id}).mappings().first()
            if turn is None:
                raise KeyError(turn_id)
            storage = SyncStorageQuota(c, owner_user_id=str(turn["user_id"]))
            reservation = storage.reserve(
                StorageBucket.CORE,
                len(status.encode("utf-8")) + 128,
                resource_type="turn_state",
                resource_key=turn_id,
            )
            c.execute(text("UPDATE nlp_turns SET learning_state_json=JSON_SET(COALESCE(learning_state_json, JSON_OBJECT()), '$.guided_session_status', :status) WHERE id=:id"), {"id": turn_id, "status": status})
            storage.finalize(reservation, reconcile=True)
    def end_guided_sessions(self, *, session_id: str, status: str = "cancelled") -> int:
        if status not in {"completed", "cancelled", "expired"}: raise ValueError("invalid guided session terminal status")
        with self._runtime_begin() as c:
            return c.execute(text("UPDATE nlp_guided_sessions SET status=:status,completed_at=UTC_TIMESTAMP(6) WHERE conversation_id=:s AND status='active'"), {"s": session_id, "status": status}).rowcount
    def expire_guided_sessions(self, *, session_id: str, idle_minutes: int = 30) -> int:
        with self._runtime_begin() as c:
            return c.execute(text("UPDATE nlp_guided_sessions SET status='expired',completed_at=UTC_TIMESTAMP(6) WHERE conversation_id=:s AND status='active' AND updated_at < :cutoff"), {"s": session_id, "cutoff": _now() - timedelta(minutes=max(1, idle_minutes))}).rowcount

    def _exercise(self, row: Any) -> dict[str, Any]:
        return {"id": row["id"], "session_id": row["conversation_id"], "workspace_id": row["workspace_id"], "user_id": row["user_id"], "topic_id": row["topic_id"], "mode": row["mode"], "status": row["status"], "blueprint_snapshot": self._json(row["blueprint_snapshot_json"]), "created_at": row["created_at"], "updated_at": row["updated_at"], "completed_at": row["completed_at"]}

    def get_exercise_session(self, exercise_session_id: str):
        with self._engine.connect() as c: row = c.execute(text("SELECT * FROM nlp_exercise_sessions WHERE id=:id"), {"id": exercise_session_id}).mappings().first()
        return self._exercise(row) if row else None

    def active_exercise_session(self, *, session_id: str, topic_id: str, mode: str):
        with self._engine.connect() as c: row = c.execute(text("SELECT * FROM nlp_exercise_sessions WHERE conversation_id=:s AND topic_id=:t AND mode=:m AND status='active' ORDER BY created_at DESC LIMIT 1"), {"s": session_id, "t": topic_id, "m": mode}).mappings().first()
        return self._exercise(row) if row else None

    def active_or_latest_exercise_session(self, *, session_id: str, topic_id: str, mode: str):
        with self._engine.connect() as c: row = c.execute(text("SELECT * FROM nlp_exercise_sessions WHERE conversation_id=:s AND topic_id=:t AND mode=:m ORDER BY (status='active') DESC,created_at DESC LIMIT 1"), {"s": session_id, "t": topic_id, "m": mode}).mappings().first()
        return self._exercise(row) if row else None

    def start_exercise_session(self, *, session_id: str, workspace_id: str, user_id: str, topic_id: str, mode: str):
        if mode not in {"practice", "review"}: raise ValueError("exercise session mode must be practice or review")
        catalog = self.get_teaching_catalog(workspace_id)["catalog"]
        topic = next((item for item in catalog["topics"] if item["id"] == topic_id and item.get("status", "enabled") == "enabled"), None)
        candidates = [item for item in catalog["exercise_blueprints" if mode == "practice" else "review_blueprints"] if item.get("topic_id") == topic_id and item.get("status") == "enabled"] if topic else []
        if not candidates: return None
        record_id = str(uuid.uuid4())
        with self._runtime_begin() as c: c.execute(text("INSERT INTO nlp_exercise_sessions(id,conversation_id,workspace_id,user_id,topic_id,mode,status,blueprint_snapshot_json) VALUES(:id,:s,:w,:u,:t,:m,'active',:blueprint)"), {"id": record_id, "s": session_id, "w": workspace_id, "u": user_id, "t": topic_id, "m": mode, "blueprint": json.dumps(candidates[0], ensure_ascii=False)})
        return self.get_exercise_session(record_id)

    def end_exercise_sessions(self, *, session_id: str, status: str = "cancelled") -> int:
        if status not in {"completed", "cancelled", "expired"}: raise ValueError("invalid exercise session terminal status")
        with self._runtime_begin() as c: return c.execute(text("UPDATE nlp_exercise_sessions SET status=:status,completed_at=UTC_TIMESTAMP(6) WHERE conversation_id=:s AND status='active'"), {"s": session_id, "status": status}).rowcount

    def expire_exercise_sessions(self, *, session_id: str, idle_minutes: int = 30) -> int:
        with self._runtime_begin() as c: return c.execute(text("UPDATE nlp_exercise_sessions SET status='expired',completed_at=UTC_TIMESTAMP(6) WHERE conversation_id=:s AND status='active' AND updated_at < :cutoff"), {"s": session_id, "cutoff": _now() - timedelta(minutes=max(1, idle_minutes))}).rowcount

    def exercise_questions(self, exercise_session_id: str) -> list[dict[str, Any]]:
        with self._engine.connect() as c: rows = c.execute(text("SELECT * FROM nlp_exercise_questions WHERE exercise_session_id=:id ORDER BY sequence"), {"id": exercise_session_id}).mappings().all()
        return [{**dict(row), "rubric": self._json(row["rubric_json"])} for row in rows]

    def exercise_attempts(self, exercise_session_id: str) -> list[dict[str, Any]]:
        with self._engine.connect() as c: rows = c.execute(text("SELECT a.* FROM nlp_exercise_attempts a JOIN nlp_exercise_questions q ON q.id=a.exercise_question_id WHERE q.exercise_session_id=:id ORDER BY q.sequence,a.attempt_number"), {"id": exercise_session_id}).mappings().all()
        return [{**dict(row), "rubric_matches": self._json(row["rubric_matches_json"]), "passed": bool(row["passed"])} for row in rows]

    def learning_evidence(self, exercise_session_id: str) -> list[dict[str, Any]]:
        with self._engine.connect() as c: rows = c.execute(text("SELECT * FROM nlp_learning_evidence WHERE exercise_session_id=:id ORDER BY completed_at,id"), {"id": exercise_session_id}).mappings().all()
        return [{**dict(row), "blueprint_snapshot": self._json(row["blueprint_snapshot_json"]), "knowledge_point_ids": self._json(row["blueprint_snapshot_json"]).get("knowledge_point_ids", [])} for row in rows]

    def exercise_state(self, exercise_session_id: str) -> ExerciseState:
        session = self.get_exercise_session(exercise_session_id)
        if session is None: return ExerciseState()
        questions = self.exercise_questions(exercise_session_id); blueprint = session["blueprint_snapshot"]
        current = next((item for item in reversed(questions) if item["status"] == "awaiting_answer"), None)
        rubric = [str(point.get("criterion", point)) if isinstance(point, dict) else str(point) for point in blueprint.get("rubric", [])]
        attempts = self.exercise_attempts(exercise_session_id)
        if session["status"] != "active": return ExerciseState(blueprint_id=blueprint.get("id"), exercise_session_id=exercise_session_id, rubric=rubric, question_number=len(questions), question_count=1, attempt=len(attempts), status="completed")
        if current is None: return ExerciseState(blueprint_id=blueprint.get("id"), exercise_session_id=exercise_session_id, rubric=rubric, question_number=len(questions)+1, question_count=1, status="idle")
        return ExerciseState(blueprint_id=blueprint.get("id"), exercise_session_id=exercise_session_id, question=current["question"], rubric=rubric, question_number=int(current["sequence"]), question_count=1, attempt=sum(item["exercise_question_id"] == current["id"] for item in attempts), status="awaiting_answer")

    def record_exercise_question(self, exercise_session_id: str, question: str):
        question = question.strip()
        if not question: raise ValueError("exercise question must not be empty")
        session = self.get_exercise_session(exercise_session_id)
        if session is None or session["status"] != "active": raise ValueError("exercise session is not active")
        questions = self.exercise_questions(exercise_session_id)
        if any(item["status"] == "awaiting_answer" for item in questions): raise ValueError("exercise already has an unanswered question")
        if len(questions) >= 1: raise ValueError("exercise question count is complete")
        record = {"id": str(uuid.uuid4()), "exercise_session_id": exercise_session_id, "sequence": 1, "question": question, "rubric": session["blueprint_snapshot"].get("rubric", []), "status": "awaiting_answer"}
        with self._runtime_begin() as c:
            self._lock_turn_for_write(c)
            c.execute(text("INSERT INTO nlp_exercise_questions(id,exercise_session_id,sequence,question,rubric_json,status) VALUES(:id,:session,:sequence,:question,:rubric,:status)"), {"id": record["id"], "session": exercise_session_id, "sequence": 1, "question": question, "rubric": json.dumps(record["rubric"], ensure_ascii=False), "status": "awaiting_answer"})
            self._lock_turn_for_write(c)
        return record

    def grade_exercise_answer(self, exercise_session_id: str, *, answer: str, matches: list[dict[str, Any]], feedback: str) -> ExerciseState:
        session = self.get_exercise_session(exercise_session_id)
        if session is None or session["status"] != "active": raise ValueError("exercise session is not active")
        question = next((item for item in reversed(self.exercise_questions(exercise_session_id)) if item["status"] == "awaiting_answer"), None)
        if question is None: raise ValueError("exercise has no unanswered question")
        rubric = question["rubric"]
        if {item.get("criterion_index") for item in matches if isinstance(item, dict)} != set(range(len(rubric))) or len(matches) != len(rubric): raise ValueError("grading result does not match blueprint rubric")
        weights = [max(0.0, float(point.get("weight", 1) if isinstance(point, dict) else 1)) for point in rubric]
        score = round(sum(weights[int(item["criterion_index"])] for item in matches if item.get("achieved")) / (sum(weights) or float(len(weights) or 1)) * 100)
        normalized = [{"criterion_index": int(item["criterion_index"]), "criterion": str(rubric[int(item["criterion_index"])].get("criterion", "") if isinstance(rubric[int(item["criterion_index"])], dict) else rubric[int(item["criterion_index"])]), "weight": weights[int(item["criterion_index"])], "achieved": bool(item.get("achieved")), "evidence": str(item.get("evidence", ""))[:1000]} for item in sorted(matches, key=lambda item: int(item["criterion_index"]))]
        attempt_number = sum(item["exercise_question_id"] == question["id"] for item in self.exercise_attempts(exercise_session_id)) + 1
        with self._runtime_begin() as c:
            self._lock_turn_for_write(c)
            c.execute(text("INSERT INTO nlp_exercise_attempts(id,exercise_question_id,answer,attempt_number,rubric_matches_json,normalized_score,passed,feedback) VALUES(UUID(),:question,:answer,:attempt,:matches,:score,:passed,:feedback)"), {"question": question["id"], "answer": answer, "attempt": attempt_number, "matches": json.dumps(normalized, ensure_ascii=False), "score": score, "passed": score >= 60, "feedback": feedback[:4000]})
            c.execute(text("UPDATE nlp_exercise_questions SET status='completed' WHERE id=:id"), {"id": question["id"]})
            c.execute(text("INSERT INTO nlp_learning_evidence(id,exercise_session_id,exercise_question_id,blueprint_snapshot_json,learner_answer,normalized_score,passed,completed_at) VALUES(UUID(),:session,:question,:blueprint,:answer,:score,:passed,UTC_TIMESTAMP(6))"), {"session": exercise_session_id, "question": question["id"], "blueprint": json.dumps(session["blueprint_snapshot"], ensure_ascii=False), "answer": answer, "score": score, "passed": score >= 60})
            c.execute(text("UPDATE nlp_exercise_sessions SET status='completed',completed_at=UTC_TIMESTAMP(6) WHERE id=:id"), {"id": exercise_session_id})
            self._lock_turn_for_write(c)
        return self.exercise_state(exercise_session_id)

    def _user_settings_transaction(self, user_id: str, changes: dict[str, Any]):
        # Establish and lock this user's row before reading/merging. Both lazy
        # migration and concurrent PATCH requests must preserve unrelated fields.
        with self._engine.begin() as c:
            c.execute(text(
                "INSERT INTO nlp_user_preferences(user_id,preferences_json,revision) "
                "VALUES(:id,'{}',0) ON DUPLICATE KEY UPDATE user_id=VALUES(user_id)"
            ), {"id": user_id})
            query = text("SELECT revision,preferences_json,updated_at FROM nlp_user_preferences WHERE user_id=:id FOR UPDATE")
            row = c.execute(query, {"id": user_id}).mappings().one()
            original = self._json(row["preferences_json"])
            merged = migrate_thinking_settings({**migrate_thinking_settings(original), **changes})
            if merged != original:
                c.execute(text(
                    "UPDATE nlp_user_preferences SET preferences_json=:settings,"
                    "revision=revision+1,updated_at=UTC_TIMESTAMP(6) WHERE user_id=:id"
                ), {"id": user_id, "settings": json.dumps(merged, ensure_ascii=False)})
                row = c.execute(query, {"id": user_id}).mappings().one()
            return {"revision": int(row["revision"]), "settings": merged, "updated_at": row["updated_at"]}

    def get_user_settings(self, user_id: str):
        return self._user_settings_transaction(user_id, {})

    def update_user_settings(self, user_id: str, changes: dict[str, Any]):
        return self._user_settings_transaction(user_id, changes)

    def list_whiteboard_library(self) -> list[dict[str, Any]]:
        with self._engine.connect() as connection:
            rows = connection.execute(
                text("SELECT id, item_json, asset_code FROM nlp_whiteboard_library_items ORDER BY created_at ASC, id ASC")
            ).mappings().all()
        return [{
            **self._json(row["item_json"]),
            "asset_code": self._json(row["item_json"]).get("asset_code") or row["asset_code"] or f"WB-{str(row['id']).replace('-', '')[:8].upper()}",
        } for row in rows]

    def create_whiteboard_library_item(self, *, name: str, elements: list[dict[str, Any]], created_by: str) -> dict[str, Any]:
        item_id = str(uuid.uuid4())
        item = {
            "id": item_id,
            "asset_code": f"WB-{item_id.replace('-', '')[:8].upper()}",
            "status": "published",
            "created": int(_now().timestamp() * 1000),
            "name": name,
            "elements": elements,
        }
        with self._runtime_begin() as connection:
            connection.execute(
                text("INSERT INTO nlp_whiteboard_library_items (id,asset_code,name,item_json,created_by,created_at) VALUES(:id,:asset_code,:name,:item_json,:created_by,:created_at)"),
                {
                    "id": item["id"],
                    "asset_code": item["asset_code"],
                    "name": name,
                    "item_json": json.dumps(item, ensure_ascii=False, separators=(",", ":"), allow_nan=False),
                    "created_by": created_by,
                    "created_at": _now(),
                },
            )
        return item

    def rename_whiteboard_library_item(self, item_id: str, *, name: str) -> dict[str, Any] | None:
        with self._engine.begin() as connection:
            row = connection.execute(
                text("SELECT item_json, asset_code FROM nlp_whiteboard_library_items WHERE id=:id FOR UPDATE"),
                {"id": item_id},
            ).mappings().first()
            if row is None:
                return None
            item = {**self._json(row["item_json"]), "asset_code": self._json(row["item_json"]).get("asset_code") or row["asset_code"]}
            item["name"] = name
            connection.execute(
                text("UPDATE nlp_whiteboard_library_items SET name=:name, item_json=:item_json, updated_at=:updated_at WHERE id=:id"),
                {
                    "id": item_id,
                    "name": name,
                    "item_json": json.dumps(item, ensure_ascii=False, separators=(",", ":"), allow_nan=False),
                    "updated_at": _now(),
                },
            )
        return item

    def delete_whiteboard_library_item(self, item_id: str) -> bool:
        deleted, _ = self.delete_whiteboard_library_item_if_unreferenced(item_id)
        return deleted

    def delete_whiteboard_library_item_if_unreferenced(self, item_id: str) -> tuple[bool, int]:
        """Check references and delete under one row lock/transaction."""

        with self._engine.begin() as connection:
            item = connection.execute(
                text("SELECT asset_code FROM nlp_whiteboard_library_items WHERE id=:id FOR UPDATE"),
                {"id": item_id},
            ).mappings().first()
            if item is None:
                return False, 0
            rows = connection.execute(
                text("SELECT draft_markdown, published_markdown FROM nlp_knowledge_pages")
            ).mappings().all()
            markers = [f'asset="{item_id}"']
            if item["asset_code"]:
                markers.append(f'code="{item["asset_code"]}"')
            reference_count = sum(
                1
                for row in rows
                if any(
                    marker in (row["draft_markdown"] or "")
                    or marker in (row["published_markdown"] or "")
                    for marker in markers
                )
            )
            if reference_count:
                return False, reference_count
            result = connection.execute(
                text("DELETE FROM nlp_whiteboard_library_items WHERE id=:id"),
                {"id": item_id},
            )
            return result.rowcount > 0, 0

    def count_whiteboard_library_references(self, item_id: str) -> int:
        with self._engine.connect() as connection:
            item = connection.execute(
                text("SELECT asset_code FROM nlp_whiteboard_library_items WHERE id=:id"),
                {"id": item_id},
            ).mappings().first()
            rows = connection.execute(
                text("SELECT draft_markdown, published_markdown FROM nlp_knowledge_pages")
            ).mappings().all()
        markers = [f'asset="{item_id}"']
        if item is not None and item["asset_code"]:
            markers.append(f'code="{item["asset_code"]}"')
        return sum(1 for row in rows if any(marker in (row["draft_markdown"] or "") or marker in (row["published_markdown"] or "") for marker in markers))

    def delete_session(self, session_id: str) -> None:
        with self._runtime_begin() as c:
            c.execute(text("DELETE FROM nlp_turn_events WHERE turn_id IN (SELECT id FROM nlp_turns WHERE conversation_id=:s)"), {"s": session_id})
            c.execute(text("DELETE FROM nlp_turn_cancellations WHERE turn_id IN (SELECT id FROM nlp_turns WHERE conversation_id=:s)"), {"s": session_id})
            c.execute(text("DELETE FROM nlp_tool_audits WHERE turn_id IN (SELECT id FROM nlp_turns WHERE conversation_id=:s)"), {"s": session_id})
            c.execute(text("DELETE FROM nlp_tool_calls WHERE turn_id IN (SELECT id FROM nlp_turns WHERE conversation_id=:s)"), {"s": session_id})
            c.execute(text("DELETE FROM nlp_conversation_transcripts WHERE session_id=:s"), {"s": session_id})
            c.execute(text("DELETE FROM nlp_agent_checkpoints WHERE session_id=:s"), {"s": session_id})
            c.execute(text("DELETE FROM nlp_memory_archives WHERE session_id=:s"), {"s": session_id})
            c.execute(text("DELETE FROM nlp_langgraph_checkpoints WHERE thread_id=:s"), {"s": session_id})
            c.execute(text("DELETE FROM nlp_langgraph_checkpoint_blobs WHERE thread_id=:s"), {"s": session_id})
            c.execute(text("DELETE FROM nlp_langgraph_checkpoint_writes WHERE thread_id=:s"), {"s": session_id})
            c.execute(text("DELETE FROM nlp_observability_records WHERE session_id=:s"), {"s": session_id})
            c.execute(text("DELETE FROM nlp_turns WHERE conversation_id=:s"), {"s": session_id})
            c.execute(text("DELETE FROM nlp_conversation_messages WHERE conversation_id=:s"), {"s": session_id})
            c.execute(text("DELETE FROM nlp_guided_sessions WHERE conversation_id=:s"), {"s": session_id})
            c.execute(text("DELETE FROM nlp_exercise_sessions WHERE conversation_id=:s"), {"s": session_id})
            c.execute(text("UPDATE nlp_conversations SET status='deleted', updated_at=UTC_TIMESTAMP(6) WHERE id=:s"), {"s": session_id})

    def clear_learning_sessions(self, *, _lock_held: bool = False) -> dict[str, int]:
        """Clear learner runtime data while preserving accounts and catalogues.

        This is the MySQL counterpart of the local repository reset. The
        monitor reset is global, so all session-owned rows are removed in one
        transaction, while users, preferences, workspaces, teaching catalogues,
        usage facts, and authorization audit records remain intact.
        """
        statements = (
            ("gateway_events", "DELETE FROM nlp_turn_events"),
            ("gateway_cancellations", "DELETE FROM nlp_turn_cancellations"),
            ("gateway_tool_audits", "DELETE FROM nlp_tool_audits"),
            ("gateway_tool_calls", "DELETE FROM nlp_tool_calls"),
            ("gateway_messages", "DELETE FROM nlp_conversation_messages"),
            ("gateway_transcripts", "DELETE FROM nlp_conversation_transcripts"),
            ("gateway_checkpoints", "DELETE FROM nlp_agent_checkpoints"),
            ("gateway_langgraph_writes", "DELETE FROM nlp_langgraph_checkpoint_writes"),
            ("gateway_langgraph_blobs", "DELETE FROM nlp_langgraph_checkpoint_blobs"),
            ("gateway_langgraph_checkpoints", "DELETE FROM nlp_langgraph_checkpoints"),
            ("gateway_memory_archives", "DELETE FROM nlp_memory_archives"),
            ("gateway_memory_documents", "DELETE FROM nlp_memory_documents"),
            ("gateway_learning_evidence", "DELETE FROM nlp_learning_evidence"),
            ("gateway_exercise_attempts", "DELETE FROM nlp_exercise_attempts"),
            ("gateway_exercise_questions", "DELETE FROM nlp_exercise_questions"),
            ("gateway_exercise_sessions", "DELETE FROM nlp_exercise_sessions"),
            ("gateway_guided_sessions", "DELETE FROM nlp_guided_sessions"),
            ("gateway_turns", "DELETE FROM nlp_turns"),
            ("gateway_dead_letters", "DELETE FROM nlp_dead_letters WHERE turn_id IS NOT NULL"),
            ("gateway_dispatch_outbox", "DELETE FROM nlp_outbox_messages WHERE topic='turn.dispatch'"),
            (
                "gateway_conversations",
                "UPDATE nlp_conversations SET status='deleted', last_message_at=NULL, "
                "updated_at=UTC_TIMESTAMP(6) WHERE status <> 'deleted'",
            ),
        )
        lock = nullcontext() if _lock_held else runtime_reset_lock(
            self._engine, enabled=getattr(self, "_runtime_lock_enabled", False)
        )
        with lock:
            with self._engine.begin() as c:
                counts = {
                    key: max(0, int(c.execute(text(sql)).rowcount or 0))
                    for key, sql in statements
                }
        return counts

    def latest_event_sequence(self, turn_id: str) -> int:
        with self._engine.connect() as c: return int(c.execute(text("SELECT COALESCE(MAX(sequence),0) FROM nlp_turn_events WHERE turn_id=:id"), {"id": turn_id}).scalar_one())
    def recover_interrupted(self):
        with self._engine.connect() as connection:
            ids = connection.execute(text("SELECT id FROM nlp_turns WHERE status IN ('accepted','running')")).scalars().all()
        return [self.update_turn(turn_id, TurnStatus.INTERRUPTED, error_kind="gateway_restart",
                                 error_message="Gateway restarted before the turn completed.") for turn_id in ids]

    def prune_events(self, *, retention_days: int, max_events_per_session: int, now: datetime | None = None):
        cutoff = (now or _now()) - timedelta(days=max(1, retention_days))
        eligible = (
            " FROM nlp_turn_events e JOIN nlp_turns t ON t.id=e.turn_id "
            "WHERE e.created_at < :cutoff AND t.status IN ('completed','failed','cancelled','interrupted') "
            "AND e.event_type NOT IN ('message.completed','turn.completed','turn.failed','turn.cancelled') "
        )
        # Start with the event primary-key range, avoiding a sort of all matching
        # turns and events for every page.
        candidates = text("SELECT STRAIGHT_JOIN e.id" + eligible + "AND e.id > :cursor ORDER BY e.id LIMIT :batch")
        measure = text(
            "SELECT e.id, t.user_id, OCTET_LENGTH(CAST(e.payload_json AS CHAR)) AS size_bytes"
            + eligible + "AND e.id IN :ids ORDER BY e.id FOR UPDATE"
        ).bindparams(bindparam("ids", expanding=True))
        remove = text("DELETE FROM nlp_turn_events WHERE id IN :ids").bindparams(bindparam("ids", expanding=True))
        cursor = ""
        compacted = 0
        while True:
            # Scan outside the write fence. Another gateway may prune these ids
            # before we acquire it, so measure only rows still eligible under lock.
            with self._engine.connect() as c:
                ids = c.execute(candidates, {
                    "cutoff": cutoff, "cursor": cursor, "batch": _PRUNE_BATCH_SIZE,
                }).scalars().all()
            if not ids:
                break
            cursor = ids[-1]
            with self._runtime_begin() as c:
                rows = c.execute(measure, {"cutoff": cutoff, "ids": ids}).all()
                if not rows:
                    continue
                released: dict[str, int] = {}
                for row in rows:
                    released[row.user_id] = released.get(row.user_id, 0) + int(row.size_bytes)
                quotas = {}
                for owner in sorted(released):
                    quota = SyncStorageQuota(c, owner_user_id=owner)
                    quota.begin_core_change()
                    quotas[owner] = quota
                deleted = c.execute(remove, {"ids": [row.id for row in rows]}).rowcount
                if deleted != len(rows):
                    raise RuntimeError("Pruned event count differs from locked event count")
                for owner, quota in quotas.items():
                    quota.settle_core_change(-released[owner], resource_type="turn_event", resource_key=owner)
                compacted += deleted
        with self._engine.connect() as c:
            remaining = int(c.execute(text("SELECT COUNT(*) FROM nlp_turn_events")).scalar_one())
        return {"compacted": int(compacted or 0), "capped": 0, "remaining": remaining}

    def flush(self) -> None: return None
    def health(self):
        with self._engine.connect() as c:
            count = int(c.execute(text("SELECT COUNT(*) FROM nlp_turn_events")).scalar_one())
            running_turns = int(
                c.execute(
                    text("SELECT COUNT(*) FROM nlp_turns WHERE status='running'")
                ).scalar_one()
            )
        return {
            "database": "mysql",
            "durable_events": count,
            "running_turns": running_turns,
        }

    def reconcile_capacity(self) -> dict[str, Any]:
        """Repair the persisted admission counters while serializing Turn writers."""
        with self._engine.begin() as connection:
            capacity = connection.execute(
                text(
                    "SELECT queued_count,running_count FROM nlp_runtime_capacity "
                    "WHERE scope_key='global:turns' FOR UPDATE"
                )
            ).mappings().one()
            actual = connection.execute(
                text(
                    "SELECT COALESCE(SUM(status='accepted'),0) AS queued_count, "
                    "COALESCE(SUM(status='running'),0) AS running_count "
                    "FROM nlp_turns"
                )
            ).mappings().one()
            actual_users = {
                str(row["user_id"]): int(row["active_count"])
                for row in connection.execute(
                    text(
                        "SELECT user_id,COUNT(*) AS active_count FROM nlp_turns "
                        "WHERE status IN ('accepted','running') GROUP BY user_id"
                    )
                ).mappings()
            }
            stored_users = {
                str(row["user_id"]): int(row["active_count"])
                for row in connection.execute(
                    text("SELECT user_id,active_count FROM nlp_turn_user_capacity")
                ).mappings()
            }
            drift_detected = (
                int(capacity["queued_count"]) != int(actual["queued_count"])
                or int(capacity["running_count"]) != int(actual["running_count"])
                or stored_users != actual_users
            )
            connection.execute(text("DELETE FROM nlp_turn_user_capacity"))
            if actual_users:
                connection.execute(
                    text(
                        "INSERT INTO nlp_turn_user_capacity(user_id,active_count) "
                        "VALUES(:user_id,:active_count)"
                    ),
                    [
                        {"user_id": user_id, "active_count": active_count}
                        for user_id, active_count in actual_users.items()
                    ],
                )
            connection.execute(
                text(
                    "UPDATE nlp_runtime_capacity SET queued_count=:queued, "
                    "running_count=:running, last_reconciled_at=UTC_TIMESTAMP(6), "
                    "updated_at=UTC_TIMESTAMP(6) WHERE scope_key='global:turns'"
                ),
                {"queued": actual["queued_count"], "running": actual["running_count"]},
            )
        return {
            "queued_count": int(actual["queued_count"]),
            "running_count": int(actual["running_count"]),
            "active_users": len(actual_users),
            "drift_detected": drift_detected,
        }

    def capacity_snapshot(self) -> dict[str, Any]:
        with self._engine.connect() as connection:
            row = connection.execute(
                text(
                    "SELECT queued_count,running_count,queue_capacity,"
                    "per_user_active_limit,last_reconciled_at FROM nlp_runtime_capacity "
                    "WHERE scope_key='global:turns'"
                )
            ).mappings().one()
            oldest_wait_s = connection.execute(
                text(
                    "SELECT COALESCE(TIMESTAMPDIFF(SECOND,MIN(created_at),UTC_TIMESTAMP(6)),0) "
                    "FROM nlp_turns WHERE status='accepted'"
                )
            ).scalar_one()
        return {
            "queued_count": int(row["queued_count"]),
            "running_count": int(row["running_count"]),
            "queue_capacity": int(row["queue_capacity"]),
            "per_user_active_limit": int(row["per_user_active_limit"]),
            "oldest_queued_wait_s": int(oldest_wait_s),
            "last_reconciled_at": row["last_reconciled_at"],
        }

    def operational_metrics(self) -> dict[str, Any]:
        """Return bounded-cardinality runtime counters for operator views."""
        capacity = self.capacity_snapshot()
        with self._engine.connect() as connection:
            quota = connection.execute(
                text(
                    "SELECT COALESCE(SUM(reserved_tokens),0) AS reserved_tokens, "
                    "COALESCE(SUM(unknown_usage_events),0) AS unknown_usage_events "
                    "FROM nlp_model_quota_accounts"
                )
            ).mappings().one()
            quota_leaks = int(
                connection.execute(
                    text(
                        "SELECT COUNT(*) FROM nlp_model_quota_reservations r "
                        "LEFT JOIN nlp_turns t ON t.id=r.turn_id "
                        "WHERE r.status='reserved' AND "
                        "(t.id IS NULL OR t.status NOT IN ('accepted','running')) "
                        "AND r.pending_invocations=0 AND r.unknown_usage_events=0"
                    )
                ).scalar_one()
            )
            pending_outbox = int(
                connection.execute(
                    text(
                        "SELECT COUNT(*) FROM nlp_outbox_messages "
                        "WHERE topic='turn.dispatch' AND status='pending'"
                    )
                ).scalar_one()
            )
            pending_usage = int(connection.execute(text(
                "SELECT COUNT(*) FROM nlp_model_usage_intents "
                "WHERE status IN ('pending','unknown_usage')"
            )).scalar_one())
            recoveries_1h = int(
                connection.execute(
                    text(
                        "SELECT COUNT(*) FROM nlp_turn_events WHERE event_type='turn.handover' "
                        "AND created_at>=UTC_TIMESTAMP(6)-INTERVAL 1 HOUR"
                    )
                ).scalar_one()
            )
        pool = self._engine.pool
        return {
            "queue": capacity,
            "outbox_pending": pending_outbox,
            "recoveries_last_hour": recoveries_1h,
            "quota": {
                "reserved_tokens": int(quota["reserved_tokens"]),
                "unknown_usage_events": int(quota["unknown_usage_events"]),
                "leaked_reservations": quota_leaks,
                "pending_usage_intents": pending_usage,
            },
            "database_sync_pool": {
                "size": int(pool.size()),
                "checked_out": int(pool.checkedout()),
                "overflow": int(pool.overflow()),
                "checked_in": int(pool.checkedin()),
                "timeout_s": int(getattr(pool, "_timeout", 0)),
                "checkout_latency": pool.checkout_metrics(),
            },
        }

    def reconcile_model_quota(self) -> dict[str, int | bool]:
        """Release reservations whose durable Turn is already terminal or gone.

        Lock ordering mirrors Turn settlement and usage reporting:
        Turn -> global capacity mutex -> Reservation -> Account. Counters are checked
        against the reservation rows, never silently clamped.
        """
        released = 0
        with self._engine.connect() as connection:
            candidates = connection.execute(
                text(
                    "SELECT id,turn_id FROM nlp_model_quota_reservations "
                    "WHERE status='reserved' ORDER BY created_at,id"
                )
            ).mappings().all()
        for candidate in candidates:
            with self._engine.begin() as connection:
                turn = connection.execute(
                    text("SELECT status FROM nlp_turns WHERE id=:turn FOR UPDATE"),
                    {"turn": candidate["turn_id"]},
                ).mappings().first()
                if turn is not None and turn["status"] in {"accepted", "running"}:
                    continue
                self._lock_turn_capacity(connection)
                reservation = connection.execute(
                    text(
                        "SELECT id,user_id,reserved_tokens,unknown_usage_events,pending_invocations,status "
                        "FROM nlp_model_quota_reservations WHERE id=:id FOR UPDATE"
                    ),
                    {"id": candidate["id"]},
                ).mappings().first()
                if reservation is None or reservation["status"] != "reserved":
                    continue
                if int(reservation["pending_invocations"]) or int(reservation["unknown_usage_events"]):
                    continue
                account = connection.execute(
                    text(
                        "SELECT reserved_tokens FROM nlp_model_quota_accounts "
                        "WHERE user_id=:user FOR UPDATE"
                    ),
                    {"user": reservation["user_id"]},
                ).mappings().first()
                amount = int(reservation["reserved_tokens"])
                if account is None or int(account["reserved_tokens"]) < amount:
                    raise RuntimeError("model quota reservation counter underflow")
                connection.execute(
                    text(
                        "UPDATE nlp_model_quota_accounts SET reserved_tokens=reserved_tokens-:tokens, "
                        "updated_at=UTC_TIMESTAMP(6) WHERE user_id=:user"
                    ),
                    {"tokens": amount, "user": reservation["user_id"]},
                )
                final_status = "settled" if turn is not None else "released"
                connection.execute(
                    text(
                        "UPDATE nlp_model_quota_reservations SET status=:status, "
                        "settled_tokens=used_tokens,expires_at=NULL,"
                        "finalized_at=UTC_TIMESTAMP(6) WHERE id=:id AND status='reserved'"
                    ),
                    {"status": final_status, "id": reservation["id"]},
                )
                released += 1

        # A separate transaction avoids reusing the candidates' REPEATABLE READ
        # snapshot. Admission and terminal triggers take this same mutex before
        # changing reservations/account counters. Read reservation rows with a
        # locking (current) read, never a snapshot aggregate followed by a write.
        with self._engine.begin() as connection:
            self._lock_turn_capacity(connection)
            actual: dict[str, int] = {}
            for row in connection.execute(
                text(
                    "SELECT user_id,reserved_tokens FROM nlp_model_quota_reservations "
                    "WHERE status='reserved' ORDER BY user_id,id FOR UPDATE"
                )
            ).mappings():
                user = str(row["user_id"])
                actual[user] = actual.get(user, 0) + int(row["reserved_tokens"])
            accounts = connection.execute(
                text(
                    "SELECT user_id,reserved_tokens FROM nlp_model_quota_accounts "
                    "FOR UPDATE"
                )
            ).mappings().all()
            drifted_accounts = 0
            for account in accounts:
                expected = actual.get(str(account["user_id"]), 0)
                if int(account["reserved_tokens"]) == expected:
                    continue
                connection.execute(
                    text(
                        "UPDATE nlp_model_quota_accounts SET reserved_tokens=:tokens, "
                        "updated_at=UTC_TIMESTAMP(6) WHERE user_id=:user"
                    ),
                    {"tokens": expected, "user": account["user_id"]},
                )
                drifted_accounts += 1
        return {
            "released_orphan_reservations": released,
            "reserved_counter_drifted_accounts": drifted_accounts,
            "reserved_tokens": sum(actual.values()),
            "drift_detected": bool(released or drifted_accounts),
        }

    def queue_position(self, turn_id: str) -> dict[str, int] | None:
        with self._engine.connect() as connection:
            row = connection.execute(
                text(
                    "SELECT position,waited_s FROM ("
                    "SELECT target.id, "
                    "SUM(CASE WHEN queued.status='accepted' AND "
                    "(queued.created_at < target.created_at OR "
                    "(queued.created_at = target.created_at AND queued.id <= target.id)) "
                    "THEN 1 ELSE 0 END) AS position, "
                    "TIMESTAMPDIFF(SECOND,target.created_at,UTC_TIMESTAMP(6)) AS waited_s "
                    "FROM nlp_turns target JOIN nlp_turns queued "
                    "ON queued.status='accepted' "
                    "WHERE target.id=:turn_id AND target.status='accepted' "
                    "GROUP BY target.id,target.created_at"
                    ") queue_state"
                ),
                {"turn_id": turn_id},
            ).mappings().first()
        if row is None:
            return None
        return {
            "queue_position": int(row["position"]),
            "waited_s": max(0, int(row["waited_s"])),
        }

    # Normalized teaching read/write path. The compat projection is deliberately
    # not consulted: catalog revision and entity rows are authoritative here.
    def _ensure_workspace(self, connection: Any, workspace_id: str) -> None:
        connection.execute(
            text(
                "INSERT IGNORE INTO nlp_workspaces(id,slug,name,status) "
                "VALUES(:id,:slug,:name,'active')"
            ),
            {"id": workspace_id, "slug": workspace_id[:64], "name": workspace_id[:128]},
        )

    @staticmethod
    def _json(value: Any) -> Any:
        if isinstance(value, (dict, list)):
            return value
        return json.loads(value) if value else {}

    def _read_teaching_catalog_in_connection(self, connection: Connection, workspace_id: str) -> dict[str, Any]:
        catalog = connection.execute(
            text("SELECT revision,updated_at FROM nlp_course_catalogs WHERE workspace_id=:workspace_id"),
            {"workspace_id": workspace_id},
        ).mappings().first()
        if catalog is None:
            return {
                "workspace_id": workspace_id,
                "revision": 0,
                "updated_at": None,
                "catalog": {
                    "workspace_id": workspace_id,
                    "topics": [],
                    "exercise_blueprints": [],
                    "review_blueprints": [],
                    "guided_blueprints": [],
                },
            }
        topic_rows = connection.execute(
            text("SELECT id,name,description,status,sort_order FROM nlp_course_topics WHERE workspace_id=:workspace_id ORDER BY sort_order,id"),
            {"workspace_id": workspace_id},
        ).mappings().all()
        point_rows = connection.execute(
            text("SELECT id,topic_id,name,markdown,status,sort_order FROM nlp_knowledge_points WHERE workspace_id=:workspace_id ORDER BY sort_order,id"),
            {"workspace_id": workspace_id},
        ).mappings().all()
        points_by_topic: dict[str, list[dict[str, Any]]] = {}
        for point in point_rows:
            points_by_topic.setdefault(str(point["topic_id"]), []).append(
                {
                    "id": point["id"], "name": point["name"], "markdown": point["markdown"],
                    "status": point["status"], "sort_order": point["sort_order"],
                }
            )
        topics = [
            {
                "id": row["id"], "name": row["name"], "description": row["description"],
                # ``sort_order`` is persisted for deterministic storage
                # ordering, but it is not part of the public CourseTopic
                # contract.  Keep the transport shape aligned with the
                # SQLite repository and the strict teacher schemas.
                "status": row["status"],
                "knowledge_points": points_by_topic.get(str(row["id"]), []),
            }
            for row in topic_rows
        ]
        blueprint_rows = connection.execute(
            text("SELECT kind,payload_json FROM nlp_teaching_blueprints WHERE workspace_id=:workspace_id ORDER BY id"),
            {"workspace_id": workspace_id},
        ).mappings().all()
        blueprints = {"exercise": [], "review": [], "guided": []}
        for row in blueprint_rows:
            blueprint = self._json(row["payload_json"])
            # ``kind`` is the normalized table discriminator, not a public
            # blueprint field.  Older payloads may not contain it, while newer
            # writes store it for persistence queries; strip both forms at the
            # repository boundary before Pydantic validation.
            blueprint.pop("kind", None)
            blueprints.get(str(row["kind"]), []).append(blueprint)
        value = {
            "workspace_id": workspace_id,
            "topics": topics,
            "exercise_blueprints": blueprints["exercise"],
            "review_blueprints": blueprints["review"],
            "guided_blueprints": blueprints["guided"],
        }
        return {"workspace_id": workspace_id, "revision": int(catalog["revision"]), "updated_at": catalog["updated_at"], "catalog": value}

    def get_teaching_catalog(self, workspace_id: str):
        with self._engine.connect() as connection:
            return self._read_teaching_catalog_in_connection(connection, workspace_id)

    def _write_teaching_catalog_in_connection(self, connection: Connection, workspace_id: str, catalog: dict[str, Any]) -> int:
        groups = {
            "exercise": list(catalog.get("exercise_blueprints", [])),
            "review": list(catalog.get("review_blueprints", [])),
            "guided": list(catalog.get("guided_blueprints", [])),
        }
        self._ensure_workspace(connection, workspace_id)
        row = connection.execute(
            text("SELECT revision FROM nlp_course_catalogs WHERE workspace_id=:workspace_id FOR UPDATE"),
            {"workspace_id": workspace_id},
        ).mappings().first()
        revision = int(row["revision"]) + 1 if row else 1
        if row is None:
            connection.execute(
                text("INSERT INTO nlp_course_catalogs(workspace_id,revision) VALUES(:workspace_id,:revision)"),
                {"workspace_id": workspace_id, "revision": revision},
            )
        else:
            connection.execute(
                text("UPDATE nlp_course_catalogs SET revision=:revision WHERE workspace_id=:workspace_id"),
                {"workspace_id": workspace_id, "revision": revision},
            )
        connection.execute(text("DELETE FROM nlp_teaching_blueprints WHERE workspace_id=:workspace_id"), {"workspace_id": workspace_id})
        connection.execute(text("DELETE FROM nlp_course_topics WHERE workspace_id=:workspace_id"), {"workspace_id": workspace_id})
        for topic_order, topic in enumerate(catalog.get("topics", [])):
            topic_id = str(topic["id"])
            connection.execute(
                text("INSERT INTO nlp_course_topics(id,workspace_id,name,description,status,sort_order) VALUES(:id,:workspace_id,:name,:description,:status,:sort_order)"),
                {"id": topic_id, "workspace_id": workspace_id, "name": str(topic.get("name", "")), "description": str(topic.get("description", "")), "status": str(topic.get("status", "enabled")), "sort_order": int(topic.get("sort_order", topic_order))},
            )
            for point_order, point in enumerate(topic.get("knowledge_points", [])):
                connection.execute(
                    text("INSERT INTO nlp_knowledge_points(id,workspace_id,topic_id,name,markdown,status,sort_order) VALUES(:id,:workspace_id,:topic_id,:name,:markdown,:status,:sort_order)"),
                    {"id": str(point["id"]), "workspace_id": workspace_id, "topic_id": topic_id, "name": str(point.get("name", "")), "markdown": str(point.get("markdown", "")), "status": str(point.get("status", "enabled")), "sort_order": int(point.get("sort_order", point_order))},
                )
        for kind, blueprints in groups.items():
            for blueprint in blueprints:
                connection.execute(
                    text("INSERT INTO nlp_teaching_blueprints(id,workspace_id,kind,topic_id,knowledge_point_id,status,payload_json,revision) VALUES(:id,:workspace_id,:kind,:topic_id,:knowledge_point_id,:status,:payload_json,:revision)"),
                    {"id": str(blueprint["id"]), "workspace_id": workspace_id, "kind": kind, "topic_id": str(blueprint["topic_id"]), "knowledge_point_id": blueprint.get("knowledge_point_id"), "status": str(blueprint.get("status", "draft")), "payload_json": json.dumps({**blueprint, "kind": kind}, ensure_ascii=False), "revision": int(blueprint.get("revision", 0))},
                )
        return revision

    def update_teaching_catalog(self, workspace_id: str, catalog: dict[str, Any]):
        with self._runtime_begin() as connection:
            revision = self._write_teaching_catalog_in_connection(connection, workspace_id, catalog)
        result = self.get_teaching_catalog(workspace_id)
        result["revision"] = revision
        return result

    def get_knowledge_page(self, workspace_id: str, knowledge_point_id: str) -> dict[str, Any] | None:
        with self._engine.connect() as connection:
            row = connection.execute(
                text(
                    "SELECT workspace_id,knowledge_point_id,draft_markdown,published_markdown,"
                    "revision,published_revision,updated_at FROM nlp_knowledge_pages "
                    "WHERE workspace_id=:workspace_id AND knowledge_point_id=:knowledge_point_id"
                ),
                {"workspace_id": workspace_id, "knowledge_point_id": knowledge_point_id},
            ).mappings().first()
        return dict(row) if row else None

    def find_published_workspace(
        self,
        workspace_id: str | None = None,
        candidate_workspaces: list[str] | None = None,
    ) -> str | None:
        with self._engine.connect() as connection:
            if workspace_id:
                row = connection.execute(
                    text("SELECT 1 FROM nlp_knowledge_pages WHERE workspace_id=:workspace_id AND published_markdown IS NOT NULL LIMIT 1"),
                    {"workspace_id": workspace_id},
                ).first()
                if row:
                    return workspace_id

            if candidate_workspaces:
                for cand in candidate_workspaces:
                    if cand and cand != workspace_id:
                        row = connection.execute(
                            text("SELECT 1 FROM nlp_knowledge_pages WHERE workspace_id=:workspace_id AND published_markdown IS NOT NULL LIMIT 1"),
                            {"workspace_id": cand},
                        ).first()
                        if row:
                            return cand

            row = connection.execute(
                text("SELECT 1 FROM nlp_knowledge_pages WHERE workspace_id='default' AND published_markdown IS NOT NULL LIMIT 1")
            ).first()
            if row:
                return "default"

            row = connection.execute(
                text("SELECT workspace_id FROM nlp_knowledge_pages WHERE published_markdown IS NOT NULL ORDER BY updated_at DESC LIMIT 1")
            ).mappings().first()
            if row:
                return str(row["workspace_id"])

            cat_row = connection.execute(
                text("SELECT workspace_id FROM nlp_course_topics WHERE status='enabled' ORDER BY updated_at DESC LIMIT 1")
            ).mappings().first()
            if cat_row:
                return str(cat_row["workspace_id"])

            return workspace_id

    def list_knowledge_pages(self, workspace_id: str) -> list[dict[str, Any]]:
        with self._engine.connect() as connection:
            rows = connection.execute(
                text(
                    "SELECT workspace_id,knowledge_point_id,draft_markdown,published_markdown,"
                    "revision,published_revision,updated_at FROM nlp_knowledge_pages "
                    "WHERE workspace_id=:workspace_id"
                ),
                {"workspace_id": workspace_id},
            ).mappings().all()
        return [dict(row) for row in rows]

    def get_published_knowledge_page(self, workspace_id: str, knowledge_point_id: str) -> dict[str, Any] | None:
        row = self.get_knowledge_page(workspace_id, knowledge_point_id)
        if row is not None and row["published_markdown"] is not None:
            return row
        fallback_ws = self.find_published_workspace(workspace_id)
        if fallback_ws and fallback_ws != workspace_id:
            row = self.get_knowledge_page(fallback_ws, knowledge_point_id)
            if row is not None and row["published_markdown"] is not None:
                return row
        return None

    @staticmethod
    def _check_knowledge_page_revision(current: dict[str, Any] | None, expected_revision: int | None) -> int:
        revision = int(current["revision"]) if current is not None else 0
        if expected_revision is not None and expected_revision != revision:
            raise KnowledgeBookRevisionConflictError(f"知识点教材版本冲突：当前版本为 {revision}")
        return revision

    def update_knowledge_page(
        self,
        workspace_id: str,
        knowledge_point_id: str,
        draft_markdown: str,
        *,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        with self._runtime_begin() as connection:
            row = connection.execute(
                text(
                    "SELECT workspace_id,knowledge_point_id,draft_markdown,published_markdown,"
                    "revision,published_revision,updated_at FROM nlp_knowledge_pages "
                    "WHERE workspace_id=:workspace_id AND knowledge_point_id=:knowledge_point_id FOR UPDATE"
                ),
                {"workspace_id": workspace_id, "knowledge_point_id": knowledge_point_id},
            ).mappings().first()
            current = dict(row) if row else None
            revision = self._check_knowledge_page_revision(current, expected_revision) + 1
            if current is None:
                connection.execute(
                    text(
                        "INSERT INTO nlp_knowledge_pages("
                        "id,workspace_id,knowledge_point_id,draft_markdown,revision) "
                        "VALUES(:id,:workspace_id,:knowledge_point_id,:draft_markdown,:revision)"
                    ),
                    {
                        "id": str(uuid.uuid4()),
                        "workspace_id": workspace_id,
                        "knowledge_point_id": knowledge_point_id,
                        "draft_markdown": draft_markdown,
                        "revision": revision,
                    },
                )
            else:
                connection.execute(
                    text(
                        "UPDATE nlp_knowledge_pages SET draft_markdown=:draft_markdown,revision=:revision,"
                        "updated_at=UTC_TIMESTAMP(6) "
                        "WHERE workspace_id=:workspace_id AND knowledge_point_id=:knowledge_point_id"
                    ),
                    {
                        "draft_markdown": draft_markdown,
                        "revision": revision,
                        "workspace_id": workspace_id,
                        "knowledge_point_id": knowledge_point_id,
                    },
                )
        return self.get_knowledge_page(workspace_id, knowledge_point_id)  # type: ignore[return-value]

    def publish_knowledge_page(
        self,
        workspace_id: str,
        knowledge_point_id: str,
        *,
        expected_revision: int,
        published_file_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        with self._runtime_begin() as connection:
            row = connection.execute(
                text(
                    "SELECT draft_markdown,revision FROM nlp_knowledge_pages "
                    "WHERE workspace_id=:workspace_id AND knowledge_point_id=:knowledge_point_id FOR UPDATE"
                ),
                {"workspace_id": workspace_id, "knowledge_point_id": knowledge_point_id},
            ).mappings().first()
            current = dict(row) if row else None
            if current is None:
                raise ValueError("教材页面尚未保存草稿")
            revision = self._check_knowledge_page_revision(current, expected_revision)
            if not str(current["draft_markdown"]).strip():
                raise ValueError("教材正文为空，不能发布")
            connection.execute(
                text(
                    "UPDATE nlp_knowledge_pages SET published_markdown=draft_markdown,"
                    "published_revision=:revision,updated_at=UTC_TIMESTAMP(6) "
                    "WHERE workspace_id=:workspace_id "
                    "AND knowledge_point_id=:knowledge_point_id"
                ),
                {
                    "revision": revision,
                    "workspace_id": workspace_id,
                    "knowledge_point_id": knowledge_point_id,
                },
            )
            for asset_path in self._asset_paths_from_markdown(str(current["draft_markdown"])):
                connection.execute(
                    text(
                        "UPDATE nlp_knowledge_book_assets SET published_content=draft_content,"
                        "updated_at=UTC_TIMESTAMP(6) WHERE workspace_id=:workspace_id AND asset_path=:asset_path"
                    ),
                    {"workspace_id": workspace_id, "asset_path": asset_path},
                )
            if published_file_ids is not None:
                self._replace_knowledge_book_file_refs_in_transaction(
                    connection,
                    workspace_id,
                    knowledge_point_id,
                    "published",
                    published_file_ids,
                )
        return self.get_knowledge_page(workspace_id, knowledge_point_id)  # type: ignore[return-value]

    @staticmethod
    def _asset_paths_from_markdown(markdown: str) -> set[str]:
        paths: set[str] = set()
        for raw_path in re.findall(r"/assets/(assets/[^)\s\"']+)", markdown):
            path = unquote(raw_path)
            if path.startswith("assets/") and ".." not in path.split("/"):
                paths.add(path)
        return paths

    def apply_knowledge_book_import(
        self,
        workspace_id: str,
        pages: list[dict[str, Any]],
        assets: list[dict[str, Any]],
        file_refs: dict[str, list[str]] | None = None,
    ) -> list[dict[str, Any]]:
        with self._runtime_begin() as connection:
            currents: dict[str, dict[str, Any] | None] = {}
            for page in pages:
                point_id = str(page["knowledge_point_id"])
                row = connection.execute(
                    text(
                        "SELECT workspace_id,knowledge_point_id,draft_markdown,published_markdown,"
                        "revision,published_revision,updated_at FROM nlp_knowledge_pages "
                        "WHERE workspace_id=:workspace_id AND knowledge_point_id=:knowledge_point_id FOR UPDATE"
                    ),
                    {"workspace_id": workspace_id, "knowledge_point_id": point_id},
                ).mappings().first()
                current = dict(row) if row else None
                self._check_knowledge_page_revision(current, int(page["expected_revision"]))
                currents[point_id] = current

            for page in pages:
                point_id = str(page["knowledge_point_id"])
                current = currents[point_id]
                revision = int(page["expected_revision"]) + 1
                if current is None:
                    connection.execute(
                        text(
                            "INSERT INTO nlp_knowledge_pages(id,workspace_id,knowledge_point_id,draft_markdown,revision) "
                            "VALUES(:id,:workspace_id,:knowledge_point_id,:draft_markdown,:revision)"
                        ),
                        {
                            "id": str(uuid.uuid4()),
                            "workspace_id": workspace_id,
                            "knowledge_point_id": point_id,
                            "draft_markdown": str(page["content_markdown"]),
                            "revision": revision,
                        },
                    )
                else:
                    connection.execute(
                        text(
                            "UPDATE nlp_knowledge_pages SET draft_markdown=:draft_markdown,revision=:revision,"
                            "updated_at=UTC_TIMESTAMP(6) WHERE workspace_id=:workspace_id "
                            "AND knowledge_point_id=:knowledge_point_id"
                        ),
                        {
                            "draft_markdown": str(page["content_markdown"]),
                            "revision": revision,
                            "workspace_id": workspace_id,
                            "knowledge_point_id": point_id,
                        },
                    )

            for asset in assets:
                content = bytes(asset["content"])
                connection.execute(
                    text(
                        "INSERT INTO nlp_knowledge_book_assets(workspace_id,asset_path,media_type,draft_content,"
                        "size_bytes,sha256) VALUES(:workspace_id,:asset_path,:media_type,:draft_content,:size_bytes,:sha256) "
                        "ON DUPLICATE KEY UPDATE media_type=VALUES(media_type),draft_content=VALUES(draft_content),"
                        "size_bytes=VALUES(size_bytes),sha256=VALUES(sha256),updated_at=UTC_TIMESTAMP(6)"
                    ),
                    {
                        "workspace_id": workspace_id,
                        "asset_path": str(asset["asset_path"]),
                        "media_type": str(asset["media_type"]),
                        "draft_content": content,
                        "size_bytes": len(content),
                        "sha256": str(asset.get("sha256") or hashlib.sha256(content).hexdigest()),
                    },
                )
            if file_refs is not None:
                for point_id, file_ids in file_refs.items():
                    self._replace_knowledge_book_file_refs_in_transaction(
                        connection, workspace_id, str(point_id), "draft", file_ids
                    )
        return [self.get_knowledge_page(workspace_id, str(page["knowledge_point_id"])) for page in pages]  # type: ignore[list-item]

    def get_knowledge_book_asset(self, workspace_id: str, asset_path: str) -> dict[str, Any] | None:
        with self._engine.connect() as connection:
            row = connection.execute(
                text(
                    "SELECT workspace_id,asset_path,media_type,published_content AS content,size_bytes,sha256 "
                    "FROM nlp_knowledge_book_assets WHERE workspace_id=:workspace_id AND asset_path=:asset_path"
                ),
                {"workspace_id": workspace_id, "asset_path": asset_path},
            ).mappings().first()
        if row is not None and row["content"] is not None:
            return dict(row)
        fallback_ws = self.find_published_workspace(workspace_id)
        if fallback_ws and fallback_ws != workspace_id:
            with self._engine.connect() as connection:
                row = connection.execute(
                    text(
                        "SELECT workspace_id,asset_path,media_type,published_content AS content,size_bytes,sha256 "
                        "FROM nlp_knowledge_book_assets WHERE workspace_id=:workspace_id AND asset_path=:asset_path"
                    ),
                    {"workspace_id": fallback_ws, "asset_path": asset_path},
                ).mappings().first()
            if row is not None and row["content"] is not None:
                return dict(row)
        return None

    def create_knowledge_book_file(
        self,
        *,
        workspace_id: str,
        knowledge_point_id: str,
        original_name: str,
        display_name: str,
        media_type: str,
        content: bytes,
        created_by: str,
        file_id: str | None = None,
    ) -> dict[str, Any]:
        identifier = file_id or str(uuid.uuid4())
        now = _now()
        with self._runtime_begin() as connection:
            connection.execute(
                text(
                    """INSERT INTO nlp_knowledge_book_files(
                        id,workspace_id,knowledge_point_id,original_name,display_name,
                        media_type,content,size_bytes,sha256,created_by,created_at,updated_at
                    ) VALUES(:id,:workspace_id,:knowledge_point_id,:original_name,:display_name,
                        :media_type,:content,:size_bytes,:sha256,:created_by,:created_at,:updated_at)"""
                ),
                {
                    "id": identifier,
                    "workspace_id": workspace_id,
                    "knowledge_point_id": knowledge_point_id,
                    "original_name": original_name,
                    "display_name": display_name,
                    "media_type": media_type,
                    "content": content,
                    "size_bytes": len(content),
                    "sha256": hashlib.sha256(content).hexdigest(),
                    "created_by": created_by,
                    "created_at": now,
                    "updated_at": now,
                },
            )
        return self.get_knowledge_book_file(workspace_id, identifier)  # type: ignore[return-value]

    def get_knowledge_book_file(
        self,
        workspace_id: str,
        file_id: str,
        *,
        include_content: bool = True,
    ) -> dict[str, Any] | None:
        columns = "id,workspace_id,knowledge_point_id,original_name,display_name,media_type,size_bytes,sha256,created_by,created_at,updated_at"
        if include_content:
            columns += ",content"
        with self._engine.connect() as connection:
            row = connection.execute(
                text(
                    f"SELECT {columns} FROM nlp_knowledge_book_files "
                    "WHERE workspace_id=:workspace_id AND id=:id"
                ),
                {"workspace_id": workspace_id, "id": file_id},
            ).mappings().first()
        return dict(row) if row is not None else None

    def list_knowledge_book_files(
        self,
        workspace_id: str,
        knowledge_point_id: str,
        *,
        include_content: bool = False,
    ) -> list[dict[str, Any]]:
        columns = "id,workspace_id,knowledge_point_id,original_name,display_name,media_type,size_bytes,sha256,created_by,created_at,updated_at"
        if include_content:
            columns += ",content"
        with self._engine.connect() as connection:
            rows = connection.execute(
                text(
                    f"SELECT {columns} FROM nlp_knowledge_book_files "
                    "WHERE workspace_id=:workspace_id AND knowledge_point_id=:knowledge_point_id "
                    "ORDER BY created_at,id"
                ),
                {"workspace_id": workspace_id, "knowledge_point_id": knowledge_point_id},
            ).mappings().all()
        return [dict(row) for row in rows]

    def list_published_knowledge_book_files(
        self,
        workspace_id: str,
        knowledge_point_id: str,
    ) -> list[dict[str, Any]]:
        """Return metadata for files attached to the published page snapshot."""

        with self._engine.connect() as connection:
            rows = connection.execute(
                text(
                    """SELECT f.id,f.workspace_id,f.knowledge_point_id,f.original_name,
                              f.display_name,f.media_type,f.size_bytes,f.sha256,
                              f.created_by,f.created_at,f.updated_at
                       FROM nlp_knowledge_book_files AS f
                       JOIN nlp_knowledge_book_file_refs AS r
                         ON r.workspace_id=f.workspace_id AND r.file_id=f.id
                       WHERE f.workspace_id=:workspace_id AND r.knowledge_point_id=f.knowledge_point_id
                         AND r.knowledge_point_id=:knowledge_point_id
                         AND r.state='published'
                       ORDER BY r.sort_order,r.file_id"""
                ),
                {"workspace_id": workspace_id, "knowledge_point_id": knowledge_point_id},
            ).mappings().all()
        if rows:
            return [dict(row) for row in rows]
        fallback_ws = self.find_published_workspace(workspace_id)
        if fallback_ws and fallback_ws != workspace_id:
            with self._engine.connect() as connection:
                rows = connection.execute(
                    text(
                        """SELECT f.id,f.workspace_id,f.knowledge_point_id,f.original_name,
                                  f.display_name,f.media_type,f.size_bytes,f.sha256,
                                  f.created_by,f.created_at,f.updated_at
                           FROM nlp_knowledge_book_files AS f
                           JOIN nlp_knowledge_book_file_refs AS r
                             ON r.workspace_id=f.workspace_id AND r.file_id=f.id
                           WHERE f.workspace_id=:workspace_id AND r.knowledge_point_id=f.knowledge_point_id
                             AND r.knowledge_point_id=:knowledge_point_id
                             AND r.state='published'
                           ORDER BY r.sort_order,r.file_id"""
                    ),
                    {"workspace_id": fallback_ws, "knowledge_point_id": knowledge_point_id},
                ).mappings().all()
            return [dict(row) for row in rows]
        return []

    def update_knowledge_book_file(
        self,
        workspace_id: str,
        file_id: str,
        *,
        original_name: str | None = None,
        display_name: str | None = None,
        media_type: str | None = None,
        content: bytes | None = None,
    ) -> dict[str, Any]:
        current = self.get_knowledge_book_file(workspace_id, file_id)
        if current is None:
            raise FileNotFoundError(file_id)
        with self._engine.connect() as connection:
            published = connection.execute(
                text(
                    "SELECT 1 FROM nlp_knowledge_book_file_refs "
                    "WHERE workspace_id=:workspace_id AND file_id=:file_id "
                    "AND state='published' LIMIT 1"
                ),
                {"workspace_id": workspace_id, "file_id": file_id},
            ).first()
        if published is not None:
            raise ValueError("已发布文件不能原地更新，请上传新文件替换")
        next_original_name = original_name if original_name is not None else str(current["original_name"])
        next_name = display_name if display_name is not None else str(current["display_name"])
        next_media_type = media_type if media_type is not None else str(current["media_type"])
        next_content = content if content is not None else bytes(current["content"])
        with self._runtime_begin() as connection:
            connection.execute(
                text(
                    """UPDATE nlp_knowledge_book_files SET original_name=:original_name,
                        display_name=:display_name,
                        media_type=:media_type,content=:content,size_bytes=:size_bytes,
                        sha256=:sha256,updated_at=UTC_TIMESTAMP(6)
                       WHERE workspace_id=:workspace_id AND id=:id"""
                ),
                {
                    "original_name": next_original_name,
                    "display_name": next_name,
                    "media_type": next_media_type,
                    "content": next_content,
                    "size_bytes": len(next_content),
                    "sha256": hashlib.sha256(next_content).hexdigest(),
                    "workspace_id": workspace_id,
                    "id": file_id,
                },
            )
        return self.get_knowledge_book_file(workspace_id, file_id)  # type: ignore[return-value]

    def delete_knowledge_book_file(self, workspace_id: str, file_id: str) -> bool:
        with self._runtime_begin() as connection:
            referenced = connection.execute(
                text(
                    "SELECT 1 FROM nlp_knowledge_book_file_refs "
                    "WHERE workspace_id=:workspace_id AND file_id=:file_id LIMIT 1"
                ),
                {"workspace_id": workspace_id, "file_id": file_id},
            ).first()
            if referenced is not None:
                raise ValueError("文件仍被教材引用，不能删除")
            result = connection.execute(
                text(
                    "DELETE FROM nlp_knowledge_book_files "
                    "WHERE workspace_id=:workspace_id AND id=:file_id"
                ),
                {"workspace_id": workspace_id, "file_id": file_id},
            )
        return result.rowcount > 0

    @staticmethod
    def _validate_knowledge_book_file_ref_state(state: str) -> None:
        if state not in {"draft", "published"}:
            raise ValueError("教材文件引用状态必须是 draft 或 published")

    def _replace_knowledge_book_file_refs_in_transaction(
        self,
        connection: Connection,
        workspace_id: str,
        knowledge_point_id: str,
        state: str,
        file_ids: list[str],
    ) -> None:
        self._validate_knowledge_book_file_ref_state(state)
        ordered_ids = list(dict.fromkeys(str(file_id) for file_id in file_ids))
        for file_id in ordered_ids:
            row = connection.execute(
                text(
                    "SELECT knowledge_point_id FROM nlp_knowledge_book_files "
                    "WHERE workspace_id=:workspace_id AND id=:file_id"
                ),
                {"workspace_id": workspace_id, "file_id": file_id},
            ).mappings().first()
            if row is None:
                raise FileNotFoundError(file_id)
            if str(row["knowledge_point_id"]) != knowledge_point_id:
                raise ValueError("教材文件不能跨知识点引用")
        connection.execute(
            text(
                "DELETE FROM nlp_knowledge_book_file_refs WHERE workspace_id=:workspace_id "
                "AND knowledge_point_id=:knowledge_point_id AND state=:state"
            ),
            {
                "workspace_id": workspace_id,
                "knowledge_point_id": knowledge_point_id,
                "state": state,
            },
        )
        now = _now()
        for index, file_id in enumerate(ordered_ids):
            connection.execute(
                text(
                    """INSERT INTO nlp_knowledge_book_file_refs(
                        workspace_id,knowledge_point_id,file_id,state,sort_order,created_at
                    ) VALUES(:workspace_id,:knowledge_point_id,:file_id,:state,:sort_order,:created_at)"""
                ),
                {
                    "workspace_id": workspace_id,
                    "knowledge_point_id": knowledge_point_id,
                    "file_id": file_id,
                    "state": state,
                    "sort_order": index,
                    "created_at": now,
                },
            )

    def set_knowledge_book_file_refs(
        self,
        workspace_id: str,
        knowledge_point_id: str,
        state: str,
        file_ids: list[str],
    ) -> None:
        with self._runtime_begin() as connection:
            self._replace_knowledge_book_file_refs_in_transaction(
                connection, workspace_id, knowledge_point_id, state, file_ids
            )

    def list_knowledge_book_file_refs(
        self,
        workspace_id: str,
        knowledge_point_id: str,
        state: str,
    ) -> list[str]:
        self._validate_knowledge_book_file_ref_state(state)
        with self._engine.connect() as connection:
            rows = connection.execute(
                text(
                    "SELECT file_id FROM nlp_knowledge_book_file_refs "
                    "WHERE workspace_id=:workspace_id AND knowledge_point_id=:knowledge_point_id "
                    "AND state=:state ORDER BY sort_order,file_id"
                ),
                {
                    "workspace_id": workspace_id,
                    "knowledge_point_id": knowledge_point_id,
                    "state": state,
                },
            ).mappings().all()
        return [str(row["file_id"]) for row in rows]

    def publish_knowledge_book_file_refs(
        self,
        workspace_id: str,
        knowledge_point_id: str,
    ) -> list[str]:
        """Promote the current draft references as one atomic page snapshot."""

        with self._runtime_begin() as connection:
            draft_rows = connection.execute(
                text(
                    "SELECT file_id,sort_order FROM nlp_knowledge_book_file_refs "
                    "WHERE workspace_id=:workspace_id AND knowledge_point_id=:knowledge_point_id "
                    "AND state='draft' ORDER BY sort_order,file_id"
                ),
                {"workspace_id": workspace_id, "knowledge_point_id": knowledge_point_id},
            ).mappings().all()
            connection.execute(
                text(
                    "DELETE FROM nlp_knowledge_book_file_refs WHERE workspace_id=:workspace_id "
                    "AND knowledge_point_id=:knowledge_point_id AND state='published'"
                ),
                {"workspace_id": workspace_id, "knowledge_point_id": knowledge_point_id},
            )
            now = _now()
            for row in draft_rows:
                connection.execute(
                    text(
                        """INSERT INTO nlp_knowledge_book_file_refs(
                            workspace_id,knowledge_point_id,file_id,state,sort_order,created_at
                        ) VALUES(:workspace_id,:knowledge_point_id,:file_id,'published',:sort_order,:created_at)"""
                    ),
                    {
                        "workspace_id": workspace_id,
                        "knowledge_point_id": knowledge_point_id,
                        "file_id": str(row["file_id"]),
                        "sort_order": int(row["sort_order"]),
                        "created_at": now,
                    },
                )
        return [str(row["file_id"]) for row in draft_rows]

    def get_published_knowledge_book_file(
        self,
        workspace_id: str,
        file_id: str,
    ) -> dict[str, Any] | None:
        with self._engine.connect() as connection:
            row = connection.execute(
                text(
                    """SELECT f.id,f.workspace_id,f.knowledge_point_id,f.original_name,
                              f.display_name,f.media_type,f.content,f.size_bytes,f.sha256,
                              f.created_by,f.created_at,f.updated_at
                       FROM nlp_knowledge_book_files AS f
                       JOIN nlp_knowledge_book_file_refs AS r
                         ON r.workspace_id=f.workspace_id AND r.file_id=f.id
                       WHERE f.workspace_id=:workspace_id AND f.id=:file_id
                         AND r.knowledge_point_id=f.knowledge_point_id AND r.state='published'"""
                ),
                {"workspace_id": workspace_id, "file_id": file_id},
            ).mappings().first()
        if row is not None:
            return dict(row)
        fallback_ws = self.find_published_workspace(workspace_id)
        if fallback_ws and fallback_ws != workspace_id:
            with self._engine.connect() as connection:
                row = connection.execute(
                    text(
                        """SELECT f.id,f.workspace_id,f.knowledge_point_id,f.original_name,
                                  f.display_name,f.media_type,f.content,f.size_bytes,f.sha256,
                                  f.created_by,f.created_at,f.updated_at
                           FROM nlp_knowledge_book_files AS f
                           JOIN nlp_knowledge_book_file_refs AS r
                             ON r.workspace_id=f.workspace_id AND r.file_id=f.id
                           WHERE f.workspace_id=:workspace_id AND f.id=:file_id
                             AND r.knowledge_point_id=f.knowledge_point_id AND r.state='published'"""
                    ),
                    {"workspace_id": fallback_ws, "file_id": file_id},
                ).mappings().first()
            if row is not None:
                return dict(row)
        return None

    def teaching_topic(self, workspace_id: str, topic_id: str):
        catalog = self.get_teaching_catalog(workspace_id)["catalog"]
        topic = next((item for item in catalog["topics"] if item["id"] == topic_id and item.get("status", "enabled") == "enabled"), None)
        if topic is None:
            return None
        points = [item for item in topic["knowledge_points"] if item.get("status", "enabled") == "enabled"]
        if sum(len(str(item.get("markdown") or item.get("name") or "")) for item in points) > self.knowledge_point_prompt_budget:
            raise TeachingConfigurationError(f"主题“{topic_id}”的知识点内容超过提示词预算")
        return {"id": topic_id, "name": topic.get("name", topic_id), "description": topic.get("description", ""), "knowledge_points": points}

    def select_guided_blueprint(self, *, workspace_id: str, topic_id: str):
        return next((item for item in self.get_teaching_catalog(workspace_id)["catalog"]["guided_blueprints"] if item.get("topic_id") == topic_id and item.get("status", "enabled") == "enabled"), None)

    def list_classroom_book_targets(self) -> list[dict[str, Any]]:
        """List all active classrooms with workspace and textbook summary counts."""
        with self._engine.connect() as connection:
            classrooms = connection.execute(
                text(
                    "SELECT c.id AS classroom_id,c.name AS classroom_name,c.workspace_id,"
                    "COALESCE(w.name, c.workspace_id) AS workspace_name "
                    "FROM nlp_classrooms c "
                    "LEFT JOIN nlp_workspaces w ON w.id=c.workspace_id "
                    "WHERE c.status='active' "
                    "ORDER BY c.name,c.id"
                )
            ).mappings().all()
            if not classrooms:
                return []
            classroom_ids = sorted({str(row["classroom_id"]) for row in classrooms})
            workspace_ids = sorted({str(row["workspace_id"]) for row in classrooms})

            teacher_rows = connection.execute(
                text(
                    "SELECT m.classroom_id,u.display_name,u.username "
                    "FROM nlp_classroom_members m "
                    "JOIN nlp_users u ON u.id=m.user_id "
                    "WHERE m.classroom_id IN :classroom_ids "
                    "AND m.member_role='teacher' AND m.status='active' "
                    "AND u.status='active' AND u.deleted_at IS NULL "
                    "ORDER BY u.display_name,u.username"
                ).bindparams(bindparam("classroom_ids", expanding=True)),
                {"classroom_ids": classroom_ids},
            ).mappings().all()
            teachers_by_classroom: dict[str, list[str]] = {}
            for row in teacher_rows:
                label = str(row["display_name"] or row["username"] or "").strip()
                if label:
                    teachers_by_classroom.setdefault(str(row["classroom_id"]), []).append(label)

            topic_counts = {
                str(row["workspace_id"]): int(row["cnt"])
                for row in connection.execute(
                    text(
                        "SELECT workspace_id,COUNT(*) AS cnt FROM nlp_course_topics "
                        "WHERE workspace_id IN :workspace_ids GROUP BY workspace_id"
                    ).bindparams(bindparam("workspace_ids", expanding=True)),
                    {"workspace_ids": workspace_ids},
                ).mappings().all()
            }
            published_counts = {
                str(row["workspace_id"]): int(row["cnt"])
                for row in connection.execute(
                    text(
                        "SELECT workspace_id,COUNT(*) AS cnt FROM nlp_knowledge_pages "
                        "WHERE workspace_id IN :workspace_ids AND published_markdown IS NOT NULL "
                        "GROUP BY workspace_id"
                    ).bindparams(bindparam("workspace_ids", expanding=True)),
                    {"workspace_ids": workspace_ids},
                ).mappings().all()
            }
        return [
            {
                "classroom_id": str(row["classroom_id"]),
                "classroom_name": str(row["classroom_name"]),
                "workspace_id": str(row["workspace_id"]),
                "workspace_name": str(row["workspace_name"]),
                "teacher_names": teachers_by_classroom.get(str(row["classroom_id"]), []),
                "topic_count": topic_counts.get(str(row["workspace_id"]), 0),
                "published_page_count": published_counts.get(str(row["workspace_id"]), 0),
            }
            for row in classrooms
        ]

    def distribute_teaching_book(
        self,
        *,
        source_workspace_id: str,
        target_workspaces: list[str],
        topic_ids: list[str] | None = None,
        mode: str = "merge",
        source_scope: str = "published",
        publish_immediately: bool = True,
        include_blueprints: bool = False,
        actor_user_id: str,
    ) -> dict[str, dict[str, int]]:
        """Atomically clone selected textbook topics, pages, assets, files, and blueprints."""
        if mode not in {"merge", "replace"}:
            raise ValueError("下发模式必须是 merge 或 replace")
        if source_scope not in {"published", "draft"}:
            raise ValueError("来源内容范围必须是 published 或 draft")
        unique_targets = sorted({ws for ws in target_workspaces if ws})
        if not unique_targets:
            raise ValueError("请至少选择一个目标班级")
        if source_workspace_id in unique_targets:
            raise ValueError("目标班级与当前来源属于同一个工作区，无需重复下发")

        with self._runtime_begin() as connection:
            source_catalog = self._read_teaching_catalog_in_connection(
                connection, source_workspace_id
            )["catalog"]
            source_page_rows = connection.execute(
                text(
                    "SELECT workspace_id,knowledge_point_id,draft_markdown,published_markdown,"
                    "revision,published_revision,updated_at FROM nlp_knowledge_pages "
                    "WHERE workspace_id=:workspace_id"
                ),
                {"workspace_id": source_workspace_id},
            ).mappings().all()
            source_pages_by_point = {
                str(row["knowledge_point_id"]): dict(row) for row in source_page_rows
            }
            selected_topics = select_source_topics(
                source_catalog,
                source_pages_by_point,
                topic_ids=topic_ids,
                source_scope=source_scope,  # type: ignore[arg-type]
            )
            source_asset_rows = connection.execute(
                text(
                    "SELECT asset_path,media_type,draft_content,published_content,sha256 "
                    "FROM nlp_knowledge_book_assets WHERE workspace_id=:workspace_id"
                ),
                {"workspace_id": source_workspace_id},
            ).mappings().all()
            source_assets_by_path = {
                str(row["asset_path"]): dict(row) for row in source_asset_rows
            }
            source_file_rows = connection.execute(
                text(
                    "SELECT id,knowledge_point_id,original_name,display_name,media_type,"
                    "content,sha256,created_by FROM nlp_knowledge_book_files "
                    "WHERE workspace_id=:workspace_id"
                ),
                {"workspace_id": source_workspace_id},
            ).mappings().all()
            source_files_by_id = {
                str(row["id"]).lower(): dict(row) for row in source_file_rows
            }
            ref_state = "published" if source_scope == "published" else "draft"
            ref_rows = connection.execute(
                text(
                    "SELECT knowledge_point_id,file_id FROM nlp_knowledge_book_file_refs "
                    "WHERE workspace_id=:workspace_id AND state=:state "
                    "ORDER BY sort_order,file_id"
                ),
                {"workspace_id": source_workspace_id, "state": ref_state},
            ).mappings().all()
            source_file_refs_by_point: dict[str, list[str]] = {}
            for row in ref_rows:
                source_file_refs_by_point.setdefault(
                    str(row["knowledge_point_id"]), []
                ).append(str(row["file_id"]))

            summaries: dict[str, dict[str, int]] = {}
            now = _now()
            for target_ws in unique_targets:
                self._ensure_workspace(connection, target_ws)
                connection.execute(
                    text(
                        "SELECT revision FROM nlp_course_catalogs "
                        "WHERE workspace_id=:workspace_id FOR UPDATE"
                    ),
                    {"workspace_id": target_ws},
                ).first()
                target_catalog = self._read_teaching_catalog_in_connection(
                    connection, target_ws
                )["catalog"]
                plan = build_workspace_distribution_plan(
                    source_workspace_id=source_workspace_id,
                    target_workspace_id=target_ws,
                    selected_topics=selected_topics,
                    source_catalog=source_catalog,
                    source_assets_by_path=source_assets_by_path,
                    source_files_by_id=source_files_by_id,
                    source_file_refs_by_point=source_file_refs_by_point,
                    target_catalog=target_catalog,
                    mode=mode,  # type: ignore[arg-type]
                    source_scope=source_scope,  # type: ignore[arg-type]
                    publish_immediately=publish_immediately,
                    include_blueprints=include_blueprints,
                    actor_user_id=actor_user_id,
                )
                if mode == "replace":
                    for table in (
                        "nlp_knowledge_book_file_refs",
                        "nlp_knowledge_book_files",
                        "nlp_knowledge_book_assets",
                        "nlp_knowledge_pages",
                    ):
                        connection.execute(
                            text(f"DELETE FROM {table} WHERE workspace_id=:workspace_id"),
                            {"workspace_id": target_ws},
                        )

                self._write_teaching_catalog_in_connection(
                    connection, target_ws, plan.next_catalog
                )

                for file_item in plan.file_writes:
                    file_bytes = bytes(file_item["content"])
                    connection.execute(
                        text(
                            """INSERT INTO nlp_knowledge_book_files(
                                id,workspace_id,knowledge_point_id,original_name,display_name,
                                media_type,content,size_bytes,sha256,created_by,created_at,updated_at
                            ) VALUES(:id,:workspace_id,:knowledge_point_id,:original_name,:display_name,
                                :media_type,:content,:size_bytes,:sha256,:created_by,:created_at,:updated_at)
                            ON DUPLICATE KEY UPDATE
                                workspace_id=VALUES(workspace_id),
                                knowledge_point_id=VALUES(knowledge_point_id),
                                original_name=VALUES(original_name),
                                display_name=VALUES(display_name),
                                media_type=VALUES(media_type),
                                content=VALUES(content),
                                size_bytes=VALUES(size_bytes),
                                sha256=VALUES(sha256),
                                updated_at=VALUES(updated_at)"""
                        ),
                        {
                            "id": str(file_item["id"]),
                            "workspace_id": target_ws,
                            "knowledge_point_id": str(file_item["knowledge_point_id"]),
                            "original_name": str(file_item["original_name"]),
                            "display_name": str(file_item["display_name"]),
                            "media_type": str(file_item["media_type"]),
                            "content": file_bytes,
                            "size_bytes": len(file_bytes),
                            "sha256": str(file_item["sha256"]),
                            "created_by": str(file_item["created_by"]),
                            "created_at": now,
                            "updated_at": now,
                        },
                    )

                for asset_item in plan.asset_writes:
                    asset_bytes = bytes(asset_item["content"])
                    if asset_item["publish"]:
                        connection.execute(
                            text(
                                """INSERT INTO nlp_knowledge_book_assets(
                                    workspace_id,asset_path,media_type,draft_content,
                                    published_content,size_bytes,sha256
                                ) VALUES(:workspace_id,:asset_path,:media_type,:draft_content,
                                    :published_content,:size_bytes,:sha256)
                                ON DUPLICATE KEY UPDATE
                                    media_type=VALUES(media_type),
                                    draft_content=VALUES(draft_content),
                                    published_content=VALUES(published_content),
                                    size_bytes=VALUES(size_bytes),
                                    sha256=VALUES(sha256),
                                    updated_at=UTC_TIMESTAMP(6)"""
                            ),
                            {
                                "workspace_id": target_ws,
                                "asset_path": str(asset_item["asset_path"]),
                                "media_type": str(asset_item["media_type"]),
                                "draft_content": asset_bytes,
                                "published_content": asset_bytes,
                                "size_bytes": len(asset_bytes),
                                "sha256": str(asset_item["sha256"]),
                            },
                        )
                    else:
                        connection.execute(
                            text(
                                """INSERT INTO nlp_knowledge_book_assets(
                                    workspace_id,asset_path,media_type,draft_content,
                                    size_bytes,sha256
                                ) VALUES(:workspace_id,:asset_path,:media_type,:draft_content,
                                    :size_bytes,:sha256)
                                ON DUPLICATE KEY UPDATE
                                    media_type=VALUES(media_type),
                                    draft_content=VALUES(draft_content),
                                    size_bytes=VALUES(size_bytes),
                                    sha256=VALUES(sha256),
                                    updated_at=UTC_TIMESTAMP(6)"""
                            ),
                            {
                                "workspace_id": target_ws,
                                "asset_path": str(asset_item["asset_path"]),
                                "media_type": str(asset_item["media_type"]),
                                "draft_content": asset_bytes,
                                "size_bytes": len(asset_bytes),
                                "sha256": str(asset_item["sha256"]),
                            },
                        )

                for page_item in plan.page_writes:
                    point_id = str(page_item["knowledge_point_id"])
                    markdown = str(page_item["markdown"])
                    publish_flag = bool(page_item["publish"])
                    existing_page = connection.execute(
                        text(
                            "SELECT revision FROM nlp_knowledge_pages "
                            "WHERE workspace_id=:workspace_id AND knowledge_point_id=:knowledge_point_id FOR UPDATE"
                        ),
                        {"workspace_id": target_ws, "knowledge_point_id": point_id},
                    ).mappings().first()
                    if existing_page is None:
                        connection.execute(
                            text(
                                "INSERT INTO nlp_knowledge_pages("
                                "id,workspace_id,knowledge_point_id,draft_markdown,"
                                "published_markdown,revision,published_revision) "
                                "VALUES(:id,:workspace_id,:knowledge_point_id,:draft_markdown,"
                                ":published_markdown,:revision,:published_revision)"
                            ),
                            {
                                "id": str(uuid.uuid4()),
                                "workspace_id": target_ws,
                                "knowledge_point_id": point_id,
                                "draft_markdown": markdown,
                                "published_markdown": markdown if publish_flag else None,
                                "revision": 1,
                                "published_revision": 1 if publish_flag else None,
                            },
                        )
                    else:
                        next_rev = int(existing_page["revision"]) + 1
                        if publish_flag:
                            connection.execute(
                                text(
                                    "UPDATE nlp_knowledge_pages SET draft_markdown=:draft_markdown,"
                                    "published_markdown=:published_markdown,revision=:revision,"
                                    "published_revision=:published_revision,updated_at=UTC_TIMESTAMP(6) "
                                    "WHERE workspace_id=:workspace_id AND knowledge_point_id=:knowledge_point_id"
                                ),
                                {
                                    "draft_markdown": markdown,
                                    "published_markdown": markdown,
                                    "revision": next_rev,
                                    "published_revision": next_rev,
                                    "workspace_id": target_ws,
                                    "knowledge_point_id": point_id,
                                },
                            )
                        else:
                            connection.execute(
                                text(
                                    "UPDATE nlp_knowledge_pages SET draft_markdown=:draft_markdown,"
                                    "revision=:revision,updated_at=UTC_TIMESTAMP(6) "
                                    "WHERE workspace_id=:workspace_id AND knowledge_point_id=:knowledge_point_id"
                                ),
                                {
                                    "draft_markdown": markdown,
                                    "revision": next_rev,
                                    "workspace_id": target_ws,
                                    "knowledge_point_id": point_id,
                                },
                            )
                    file_ids = list(page_item["file_ids"])
                    self._replace_knowledge_book_file_refs_in_transaction(
                        connection, target_ws, point_id, "draft", file_ids
                    )
                    if publish_flag:
                        self._replace_knowledge_book_file_refs_in_transaction(
                            connection, target_ws, point_id, "published", file_ids
                        )

                summaries[target_ws] = plan.summary
        return summaries

    def close(self) -> None:
        if self.quota_service is not None:
            self.quota_service.close()
        if not getattr(self, "_closed", False):
            self._closed = True
            release_engine(self._engine)
