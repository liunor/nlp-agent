"""Authenticated AgentSession ports for production and legacy test adapters."""

from __future__ import annotations

import asyncio
import json
import shutil
import time
from pathlib import Path
from typing import Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from core.identity import AccessDeniedError, AuthenticatedPrincipal
from core.rbac import Permission, authorization_service
from core.session_context import SessionContext, local_context_repository
from server.agent.session_storage import (
    CHAT_HISTORY_DIR,
    _load_sessions_index,
    _save_sessions_index,
    get_session_transcript_path,
)
from server.agent.node.session_storage import DATA_DIR
from server.session.title_text import clean_title
from server.infrastructure.mysql.models import (
    AgentCheckpointModel,
    ConversationMessageModel,
    ConversationModel,
    ConversationTranscriptModel,
    ExerciseSessionModel,
    GuidedSessionModel,
    LangGraphCheckpointBlobModel,
    LangGraphCheckpointModel,
    LangGraphCheckpointWriteModel,
    MemoryArchiveModel,
    ObservabilityRecordModel,
    ToolAuditModel,
    ToolCallModel,
    TurnCancellationModel,
    TurnEventModel,
    TurnModel,
)
from server.storage.policy import StorageBucket
from server.storage.quota import AsyncStorageQuota

# Short sidebar fallback title derived from a session's first user question.
# The LLM summarizer writes the authoritative topic on the conversation row;
# until that lands (or when it fails), the sidebar shows the original question
# instead of the generic "new conversation" label.  This is derived from the
# turn text already stored on the session, so nothing is persisted separately.
def _first_question_title(input_text: str | None) -> str:
    if not input_text:
        return ""
    return clean_title(input_text, ellipsis=True)


async def _first_question_titles(
    session: AsyncSession, conversation_ids: list[str]
) -> dict[str, str]:
    """Map conversation id -> derived first-question title (earliest turn).

    Only the earliest turn per conversation is fetched (a window function),
    rather than streaming every turn for every untitled session into Python.
    """
    row_number = func.row_number().over(
        partition_by=TurnModel.conversation_id,
        order_by=(TurnModel.created_at, TurnModel.id),
    ).label("rn")
    earliest = (
        select(TurnModel.conversation_id, TurnModel.input_text, row_number)
        .where(TurnModel.conversation_id.in_(conversation_ids))
        .subquery()
    )
    rows = (
        await session.execute(
            select(earliest.c.conversation_id, earliest.c.input_text).where(
                earliest.c.rn == 1
            )
        )
    ).all()
    titles: dict[str, str] = {}
    for conversation_id, input_text in rows:
        title = _first_question_title(input_text)
        if title:
            titles[conversation_id] = title
    return titles


class DatabaseSessionService:
    """MySQL-backed AgentSession port used by production gateways.

    ``ConversationModel`` is the durable AgentSession aggregate.  The local
    JSON index remains available only for explicitly injected legacy adapters;
    production session ownership and lifecycle are resolved from MySQL.
    """

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = session_factory

    @staticmethod
    def _context(row: ConversationModel) -> SessionContext:
        return SessionContext(
            session_id=row.id,
            user_id=row.owner_user_id,
            workspace_id=row.workspace_id,
            channel=row.channel,
        )

    @staticmethod
    def _summary(row: ConversationModel) -> dict[str, Any]:
        return {
            "session_id": row.id,
            "created_at": row.created_at,
            "last_active": row.last_message_at or row.updated_at or row.created_at,
            "user_id": row.owner_user_id,
            "workspace_id": row.workspace_id,
            "channel": row.channel,
            "title_is_manual": bool(row.title_is_manual),
        }

    @staticmethod
    def _scope(principal: AuthenticatedPrincipal):
        statement = select(ConversationModel).where(
            ConversationModel.owner_user_id == principal.user_id
        )
        if "*" not in principal.workspace_ids:
            statement = statement.where(
                ConversationModel.workspace_id.in_(principal.workspace_ids)
            )
        return statement

    async def create(
        self,
        principal: AuthenticatedPrincipal,
        *,
        workspace_id: str = "default",
        channel: str = "web",
    ) -> SessionContext:
        authorization_service.require(
            principal, Permission.AGENT_SESSION_CREATE, workspace_id=workspace_id
        )
        principal.require_workspace(workspace_id)
        context = SessionContext.create(
            user_id=principal.user_id,
            workspace_id=workspace_id,
            channel=channel,
        )
        async with self._sessions.begin() as session:
            quota = AsyncStorageQuota(session, owner_user_id=principal.user_id, roles=principal.roles)
            # New Web conversations have an empty title. Channel metadata is not billable.
            actual_bytes = len(context.session_id.encode("utf-8"))
            reservation = await quota.reserve(
                StorageBucket.CORE,
                actual_bytes,
                resource_type="conversation",
                resource_key=context.session_id,
            )
            session.add(
                ConversationModel(
                    id=context.session_id,
                    workspace_id=workspace_id,
                    owner_user_id=principal.user_id,
                    channel=channel,
                )
            )
            await quota.finalize(reservation, actual_bytes=actual_bytes, reconcile=False)
        return context

    async def resolve(
        self, principal: AuthenticatedPrincipal, session_id: str
    ) -> SessionContext:
        async with self._sessions() as session:
            row = await session.scalar(
                select(ConversationModel).where(
                    ConversationModel.id == session_id,
                    ConversationModel.owner_user_id == principal.user_id,
                    ConversationModel.status == "active",
                )
            )
        if row is None:
            raise FileNotFoundError(f"session not found: {session_id}")
        context = self._context(row)
        authorization_service.require(
            principal, Permission.AGENT_SESSION_READ, workspace_id=context.workspace_id
        )
        principal.require_context(context)
        return context

    async def list(self, principal: AuthenticatedPrincipal) -> list[dict[str, Any]]:
        return (await self.list_page(principal, limit=200))["items"]

    async def list_page(
        self,
        principal: AuthenticatedPrincipal,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        authorization_service.require(principal, Permission.AGENT_SESSION_READ)
        statement = self._scope(principal).where(ConversationModel.status == "active")
        page_limit = max(1, min(limit, 200))
        page_offset = max(0, offset)
        async with self._sessions() as session:
            total = int(
                await session.scalar(
                    select(func.count()).select_from(statement.order_by(None).subquery())
                )
                or 0
            )
            rows = list(
                (
                    await session.scalars(
                        statement.order_by(
                            ConversationModel.last_message_at.desc(),
                            ConversationModel.created_at.desc(),
                            ConversationModel.id.desc(),
                        )
                        .offset(page_offset)
                        .limit(page_limit)
                    )
                ).all()
            )
            empty_ids = [row.id for row in rows if not row.title]
            first_titles = (
                await _first_question_titles(session, empty_ids) if empty_ids else {}
            )
        items = []
        for row in rows:
            item = self._summary(row)
            item["title"] = row.title or first_titles.get(row.id, "")
            items.append(item)
        return {
            "items": items,
            "total": total,
            "offset": page_offset,
            "limit": page_limit,
            "has_more": page_offset + len(rows) < total,
        }

    async def messages(
        self, principal: AuthenticatedPrincipal, session_id: str
    ) -> list[dict[str, Any]]:
        await self.resolve(principal, session_id)
        async with self._sessions() as session:
            rows = list(
                (
                    await session.scalars(
                        select(ConversationTranscriptModel)
                        .where(ConversationTranscriptModel.session_id == session_id)
                        .order_by(ConversationTranscriptModel.id)
                    )
                ).all()
            )
        # Transcript rows have no created_at column. Their parent UUID chain
        # is the ordering source; UUID primary keys are not chronological.
        remaining = {row.message_uuid: row for row in rows}
        ordered = []
        while remaining:
            ready = [row for row in remaining.values() if row.parent_uuid not in remaining]
            if not ready:
                raise ValueError("cyclic transcript parent chain")
            for row in ready:
                ordered.append(row)
                remaining.pop(row.message_uuid)
        return [
            {
                "uuid": row.message_uuid,
                "parentUuid": row.parent_uuid,
                "sessionId": row.session_id,
                "timestamp": None,
                "type": row.message_type,
                "role": row.role,
                "content": row.content_json.get("content", row.content_json)
                if isinstance(row.content_json, dict)
                else row.content_json,
                "toolCalls": row.tool_json.get("tool_calls", [])
                if isinstance(row.tool_json, dict)
                else row.tool_json,
            }
            for row in ordered
        ]

    async def touch(
        self, principal: AuthenticatedPrincipal, session_id: str
    ) -> SessionContext:
        context = await self.resolve(principal, session_id)
        authorization_service.require(
            principal, Permission.AGENT_SESSION_UPDATE, workspace_id=context.workspace_id
        )
        async with self._sessions.begin() as session:
            await session.execute(
                update(ConversationModel)
                .where(ConversationModel.id == session_id, ConversationModel.owner_user_id == principal.user_id)
                .values(last_message_at=func.utc_timestamp(6))
            )
        return context

    async def rename(
        self, principal: AuthenticatedPrincipal, session_id: str, title: str
    ) -> dict[str, str]:
        context = await self.resolve(principal, session_id)
        authorization_service.require(
            principal, Permission.AGENT_SESSION_UPDATE, workspace_id=context.workspace_id
        )
        title = (title or "").strip()
        if not title:
            raise ValueError("title must not be empty")
        async with self._sessions.begin() as session:
            quota = AsyncStorageQuota(session, owner_user_id=principal.user_id, roles=principal.roles)
            async with quota.track_title_change(session_id):
                await session.execute(
                    update(ConversationModel)
                    .where(
                        ConversationModel.id == session_id,
                        ConversationModel.owner_user_id == principal.user_id,
                    )
                    .values(title=title[:255], title_is_manual=True)
                )
        return {"session_id": session_id, "title": title[:255]}

    async def delete(
        self, principal: AuthenticatedPrincipal, session_id: str
    ) -> SessionContext:
        context = await self.resolve(principal, session_id)
        authorization_service.require(
            principal, Permission.AGENT_SESSION_DELETE, workspace_id=context.workspace_id
        )
        async with self._sessions.begin() as session:
            turn_ids = select(TurnModel.id).where(TurnModel.conversation_id == session_id)
            for statement in (
                delete(ConversationMessageModel).where(
                    ConversationMessageModel.conversation_id == session_id
                ),
                delete(ExerciseSessionModel).where(
                    ExerciseSessionModel.conversation_id == session_id
                ),
                delete(GuidedSessionModel).where(
                    GuidedSessionModel.conversation_id == session_id
                ),
                delete(ConversationTranscriptModel).where(
                    ConversationTranscriptModel.session_id == session_id
                ),
                delete(AgentCheckpointModel).where(
                    AgentCheckpointModel.session_id == session_id
                ),
                delete(MemoryArchiveModel).where(MemoryArchiveModel.session_id == session_id),
                delete(LangGraphCheckpointModel).where(
                    LangGraphCheckpointModel.thread_id == session_id
                ),
                delete(LangGraphCheckpointBlobModel).where(
                    LangGraphCheckpointBlobModel.thread_id == session_id
                ),
                delete(LangGraphCheckpointWriteModel).where(
                    LangGraphCheckpointWriteModel.thread_id == session_id
                ),
                delete(ObservabilityRecordModel).where(
                    ObservabilityRecordModel.session_id == session_id
                ),
                delete(ToolAuditModel).where(ToolAuditModel.turn_id.in_(turn_ids)),
                delete(ToolCallModel).where(ToolCallModel.turn_id.in_(turn_ids)),
                delete(TurnCancellationModel).where(TurnCancellationModel.turn_id.in_(turn_ids)),
                delete(TurnEventModel).where(TurnEventModel.turn_id.in_(turn_ids)),
                delete(TurnModel).where(TurnModel.conversation_id == session_id),
            ):
                await session.execute(statement)
            await session.execute(
                update(ConversationModel)
                .where(
                    ConversationModel.id == session_id,
                    ConversationModel.owner_user_id == principal.user_id,
                )
                .values(status="deleted", updated_at=func.utc_timestamp(6))
            )
            # Deletion spans turns, tool calls and binary checkpoints. Count what
            # remains, including the soft-deleted conversation's id and title.
            await AsyncStorageQuota(session, owner_user_id=principal.user_id, roles=principal.roles).reconcile()
        return context


class LocalSessionService:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()

    async def create(
        self,
        principal: AuthenticatedPrincipal,
        *,
        workspace_id: str = "default",
        channel: str = "web",
    ) -> SessionContext:
        authorization_service.require(
            principal, Permission.AGENT_SESSION_CREATE, workspace_id=workspace_id
        )
        principal.require_workspace(workspace_id)
        context = SessionContext.create(
            user_id=principal.user_id,
            workspace_id=workspace_id,
            channel=channel,
        )
        async with self._lock:
            index = await asyncio.to_thread(_load_sessions_index)
            index.setdefault("sessions", {})[context.session_id] = {
                "created_at": time.time(),
                "last_active": time.time(),
                "user_id": context.user_id,
                "workspace_id": context.workspace_id,
                "channel": context.channel,
            }
            await asyncio.to_thread(_save_sessions_index, index)
        return context

    async def resolve(
        self, principal: AuthenticatedPrincipal, session_id: str
    ) -> SessionContext:
        SessionContext(session_id=session_id)
        async with self._lock:
            index = await asyncio.to_thread(_load_sessions_index)
            metadata = index.get("sessions", {}).get(session_id)
        if metadata is None:
            raise FileNotFoundError(f"session not found: {session_id}")
        context = SessionContext(
            session_id=session_id,
            user_id=str(metadata.get("user_id", "local")),
            workspace_id=str(metadata.get("workspace_id", "default")),
            channel=str(metadata.get("channel", "local")),
        )
        authorization_service.require(
            principal, Permission.AGENT_SESSION_READ, workspace_id=context.workspace_id
        )
        principal.require_context(context)
        return context

    async def list(self, principal: AuthenticatedPrincipal) -> list[dict[str, Any]]:
        return (await self.list_page(principal, limit=200))["items"]

    async def list_page(
        self,
        principal: AuthenticatedPrincipal,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        authorization_service.require(principal, Permission.AGENT_SESSION_READ)
        async with self._lock:
            sessions = (await asyncio.to_thread(_load_sessions_index)).get("sessions", {})
        output = []
        for session_id, metadata in sessions.items():
            context = SessionContext(
                session_id=session_id,
                user_id=str(metadata.get("user_id", "local")),
                workspace_id=str(metadata.get("workspace_id", "default")),
                channel=str(metadata.get("channel", "local")),
            )
            if not principal.can_access(context):
                continue
            output.append({"session_id": session_id, **metadata})
        output = sorted(output, key=lambda item: item.get("last_active", 0), reverse=True)
        page_limit = max(1, min(limit, 200))
        page_offset = max(0, offset)
        items = output[page_offset : page_offset + page_limit]
        return {
            "items": items,
            "total": len(output),
            "offset": page_offset,
            "limit": page_limit,
            "has_more": page_offset + len(items) < len(output),
        }

    async def messages(
        self, principal: AuthenticatedPrincipal, session_id: str
    ) -> list[dict[str, Any]]:
        await self.resolve(principal, session_id)
        path = Path(get_session_transcript_path(session_id))
        if not path.exists():
            return []

        def read() -> list[dict[str, Any]]:
            rows = []
            for line in path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
            return rows

        return await asyncio.to_thread(read)

    async def touch(
        self, principal: AuthenticatedPrincipal, session_id: str
    ) -> SessionContext:
        context = await self.resolve(principal, session_id)
        authorization_service.require(
            principal, Permission.AGENT_SESSION_UPDATE, workspace_id=context.workspace_id
        )
        async with self._lock:
            index = await asyncio.to_thread(_load_sessions_index)
            metadata = index.get("sessions", {}).get(session_id)
            if metadata is not None:
                metadata["last_active"] = time.time()
                await asyncio.to_thread(_save_sessions_index, index)
        return context

    async def rename(
        self, principal: AuthenticatedPrincipal, session_id: str, title: str
    ) -> dict[str, str]:
        context = await self.resolve(principal, session_id)
        authorization_service.require(
            principal, Permission.AGENT_SESSION_UPDATE, workspace_id=context.workspace_id
        )
        title = (title or "").strip()
        if not title:
            raise ValueError("title must not be empty")
        async with self._lock:
            index = await asyncio.to_thread(_load_sessions_index)
            metadata = index.get("sessions", {}).get(session_id)
            if metadata is None:
                raise FileNotFoundError(session_id)
            metadata["title"] = title[:255]
            await asyncio.to_thread(_save_sessions_index, index)
        return {"session_id": session_id, "title": title[:255]}

    async def delete(
        self, principal: AuthenticatedPrincipal, session_id: str
    ) -> SessionContext:
        context = await self.resolve(principal, session_id)
        authorization_service.require(
            principal, Permission.AGENT_SESSION_DELETE, workspace_id=context.workspace_id
        )
        async with self._lock:
            index = await asyncio.to_thread(_load_sessions_index)
            current = index.get("sessions", {}).get(session_id)
            if current is None:
                raise FileNotFoundError(session_id)
            stored = SessionContext(
                session_id=session_id,
                user_id=str(current.get("user_id", "local")),
                workspace_id=str(current.get("workspace_id", "default")),
                channel=str(current.get("channel", "local")),
            )
            if not principal.can_access(stored):
                raise AccessDeniedError(session_id)
            index["sessions"].pop(session_id, None)
            if index.get("active_session") == session_id:
                index["active_session"] = None
            await asyncio.to_thread(_save_sessions_index, index)

        def remove_local_data() -> None:
            from server.tools.vision.input_resolver import delete_session_uploads

            transcript = Path(get_session_transcript_path(session_id))
            transcript.unlink(missing_ok=True)
            shutil.rmtree(Path(CHAT_HISTORY_DIR) / session_id, ignore_errors=True)
            shutil.rmtree(Path(DATA_DIR) / session_id, ignore_errors=True)
            local_context_repository.delete_session(context)
            delete_session_uploads(context)

        await asyncio.to_thread(remove_local_data)
        from server.memory.runtime import global_memory_runtime

        await asyncio.to_thread(
            global_memory_runtime.manager(context).delete_session_archives,
            session_id,
        )
        return context


local_session_service = LocalSessionService()
