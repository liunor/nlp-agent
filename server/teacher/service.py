from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import posixpath
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote

from server.teacher.ai_analysis import build_question_evidence
from configs.settings import settings
from core.identity import AccessDeniedError, AuthenticatedPrincipal
from core.rbac import Permission, authorization_service
from gateway.analytics_time import analytics_today
from server.teacher.archive import (
    ALLOWED_ASSET_TYPES,
    MAX_ASSET_BYTES,
    _rewrite_local_images,
    _safe_zip_path,
    _scoped_asset_path,
)
from server.teacher.ai_analysis import (
    build_ai_analysis_material,
    generate_ai_analysis,
    learning_analysis_ai_cache,
)
from server.teacher.analytics import build_analytics, build_learning_analysis, build_monthly_analytics, filter_period_rows
from server.teacher.models import (
    ExerciseBlueprint,
    GuidedBlueprint,
    LearningBookNavigationItem,
    LearningBookFile,
    LearningBookPage,
    ReviewBlueprint,
    TeacherBookImportApplyRequest,
    TeacherBookAssetInput,
    TeacherBookImportPreview,
    TeacherBookImportPreviewRequest,
    TeacherBookArchiveImportApplyRequest,
    TeacherBookArchiveImportPreview,
    TeacherBookArchiveImportPreviewRequest,
    TeacherBookArchiveItemPreview,
    TeacherBookNavigationItem,
    TeacherBookPage,
    TeacherBookFile,
    TeacherCatalog,
    TeacherAnalysisAnnotations,
    TeacherAIAnalysisRequest,
    TeachingGoals,
    UpdateTeacherAnalysisAnnotations,
    UpdateTeacherBookPage,
    UpdateTeacherBookFile,
    UpdateTeacherCatalog,
    UpdateTeachingGoals,
    PublishTeacherBookPage,
    DistributeTeacherBookRequest,
)
from server.teacher.content import normalize_teacher_markdown
from server.teacher.archive import parse_teacher_book_archive
from server.teacher.files import (
    extract_knowledge_book_file_ids,
    file_token,
    validate_knowledge_book_file,
    validate_knowledge_book_file_name,
)


class TeacherService:
    @staticmethod
    def require_teacher(
        principal: AuthenticatedPrincipal,
        workspace_id: str,
        permission: Permission = Permission.LEARNING_CONTENT_MANAGE,
    ) -> None:
        authorization_service.require(
            principal,
            permission,
            workspace_id=workspace_id,
        )

    @staticmethod
    def require_admin_distributor(
        principal: AuthenticatedPrincipal,
        workspace_id: str,
    ) -> None:
        TeacherService.require_teacher(principal, workspace_id)
        if not principal.is_admin:
            raise AccessDeniedError("仅管理员或开发者可以将教材下发到班级")

    async def _resolve_classroom_targets(
        self,
        principal: AuthenticatedPrincipal,
        gateway: Any,
        *,
        classrooms_fallback: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        targets = await gateway.list_classroom_book_targets(principal)
        if targets is not None:
            return targets
        resolved: list[dict[str, Any]] = []
        cache_counts: dict[str, tuple[int, int]] = {}
        for item in classrooms_fallback or []:
            ws_id = str(item["workspace_id"])
            if ws_id not in cache_counts:
                cat = await asyncio.to_thread(gateway.repository.get_teaching_catalog, ws_id)
                pages = await asyncio.to_thread(gateway.repository.list_knowledge_pages, ws_id)
                cache_counts[ws_id] = (
                    len(cat["catalog"].get("topics", [])),
                    sum(1 for page in pages if page.get("published_markdown") is not None),
                )
            topic_count, published_page_count = cache_counts[ws_id]
            resolved.append(
                {
                    "classroom_id": str(item["classroom_id"]),
                    "classroom_name": str(item["classroom_name"]),
                    "workspace_id": ws_id,
                    "workspace_name": str(item.get("workspace_name") or ws_id),
                    "teacher_names": list(item.get("teacher_names") or []),
                    "topic_count": topic_count,
                    "published_page_count": published_page_count,
                }
            )
        return resolved

    async def distribute_book_targets(
        self,
        principal: AuthenticatedPrincipal,
        gateway: Any,
        workspace_id: str,
        *,
        classrooms_fallback: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        self.require_admin_distributor(principal, workspace_id)
        catalog = TeacherCatalog.model_validate(
            (await gateway.get_teaching_catalog(principal, workspace_id))["catalog"]
        )
        pages = {
            str(row["knowledge_point_id"]): row
            for row in await gateway.list_knowledge_pages(principal, workspace_id)
        }
        topics = [
            {
                "id": topic.id,
                "name": topic.name,
                "status": topic.status,
                "total_points": sum(1 for pt in topic.knowledge_points if pt.status == "enabled"),
                "published_points": sum(
                    1
                    for pt in topic.knowledge_points
                    if pt.status == "enabled"
                    and (row := pages.get(pt.id)) is not None
                    and row.get("published_markdown") is not None
                    and str(row["published_markdown"]).strip()
                ),
            }
            for topic in catalog.topics
        ]
        raw_classrooms = await self._resolve_classroom_targets(
            principal, gateway, classrooms_fallback=classrooms_fallback
        )
        return {
            "source_workspace_id": workspace_id,
            "topics": topics,
            "blueprint_counts": {
                "exercise": len(catalog.exercise_blueprints),
                "review": len(catalog.review_blueprints),
                "guided": len(catalog.guided_blueprints),
            },
            "classrooms": [
                {
                    **item,
                    "is_same_workspace": str(item["workspace_id"]) == workspace_id,
                }
                for item in raw_classrooms
            ],
        }

    async def distribute_teacher_book(
        self,
        principal: AuthenticatedPrincipal,
        gateway: Any,
        workspace_id: str,
        body: DistributeTeacherBookRequest,
        *,
        classrooms_fallback: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        self.require_admin_distributor(principal, workspace_id)
        classrooms = await self._resolve_classroom_targets(
            principal, gateway, classrooms_fallback=classrooms_fallback
        )
        classroom_by_id = {str(item["classroom_id"]): item for item in classrooms}
        grouped_workspaces: dict[str, dict[str, list[str]]] = {}
        seen_cids: set[str] = set()
        for raw_cid in body.classroom_ids:
            cid = str(raw_cid)
            if cid in seen_cids:
                continue
            seen_cids.add(cid)
            target = classroom_by_id.get(cid)
            if target is None:
                raise ValueError(f"未找到目标班级：{cid}")
            target_ws = str(target["workspace_id"])
            if target_ws == workspace_id:
                raise ValueError(
                    f"班级“{target['classroom_name']}”与当前来源属于同一工作区，无需重复下发"
                )
            bucket = grouped_workspaces.setdefault(
                target_ws, {"classroom_ids": [], "classroom_names": []}
            )
            bucket["classroom_ids"].append(cid)
            bucket["classroom_names"].append(str(target["classroom_name"]))

        if not grouped_workspaces:
            raise ValueError("请至少选择一个目标班级")

        summaries = await gateway.distribute_teaching_book(
            principal,
            source_workspace_id=workspace_id,
            target_workspaces=list(grouped_workspaces.keys()),
            topic_ids=body.topic_ids,
            mode=body.mode,
            source_scope=body.source_scope,
            publish_immediately=body.publish_immediately,
            include_blueprints=body.include_blueprints,
        )
        return {
            "source_workspace_id": workspace_id,
            "mode": body.mode,
            "source_scope": body.source_scope,
            "publish_immediately": body.publish_immediately,
            "include_blueprints": body.include_blueprints,
            "targets": [
                {
                    "workspace_id": target_ws,
                    "classroom_ids": meta["classroom_ids"],
                    "classroom_names": meta["classroom_names"],
                    **summaries[target_ws],
                }
                for target_ws, meta in grouped_workspaces.items()
            ],
        }

    async def goals(self, principal: AuthenticatedPrincipal, gateway: Any, workspace_id: str) -> dict[str, Any]:
        self.require_teacher(principal, workspace_id)
        settings = await gateway.get_user_settings(principal)
        key = f"teacher_goals:{workspace_id}"
        value = settings["settings"].get(key) or TeachingGoals(workspace_id=workspace_id).model_dump(mode="json")
        return {"goals": value, "revision": settings["revision"], "updated_at": settings["updated_at"]}

    async def update_goals(self, principal: AuthenticatedPrincipal, gateway: Any, workspace_id: str, body: UpdateTeachingGoals) -> dict[str, Any]:
        self.require_teacher(principal, workspace_id)
        goals = TeachingGoals(workspace_id=workspace_id, **body.model_dump()).model_dump(mode="json")
        result = await gateway.update_user_settings(principal, {f"teacher_goals:{workspace_id}": goals})
        return {"goals": goals, "revision": result["revision"], "updated_at": result["updated_at"]}

    @staticmethod
    def _default_annotations(workspace_id: str) -> dict[str, Any]:
        return TeacherAnalysisAnnotations(workspace_id=workspace_id).model_dump(mode="json")

    async def analysis_annotations(self, principal: AuthenticatedPrincipal, gateway: Any, workspace_id: str) -> dict[str, Any]:
        self.require_teacher(principal, workspace_id, Permission.LEARNING_PROGRESS_READ_CLASSROOM)
        settings = await gateway.get_user_settings(principal)
        key = f"teacher_analysis_annotations:{workspace_id}"
        value = settings["settings"].get(key) or self._default_annotations(workspace_id)
        return {"annotations": value, "revision": settings["revision"], "updated_at": settings["updated_at"]}

    async def update_analysis_annotations(self, principal: AuthenticatedPrincipal, gateway: Any, workspace_id: str, body: UpdateTeacherAnalysisAnnotations) -> dict[str, Any]:
        self.require_teacher(principal, workspace_id, Permission.LEARNING_PROGRESS_READ_CLASSROOM)
        annotations = TeacherAnalysisAnnotations(workspace_id=workspace_id, **body.model_dump()).model_dump(mode="json")
        result = await gateway.update_user_settings(principal, {f"teacher_analysis_annotations:{workspace_id}": annotations})
        return {"annotations": annotations, "revision": result["revision"], "updated_at": result["updated_at"]}

    async def catalog(self, principal: AuthenticatedPrincipal, gateway: Any, workspace_id: str) -> dict[str, Any]:
        self.require_teacher(
            principal, workspace_id, Permission.LEARNING_PROGRESS_READ_CLASSROOM
        )
        result = await gateway.get_teaching_catalog(principal, workspace_id)
        value = TeacherCatalog.model_validate(result["catalog"])
        return {"catalog": value.model_dump(mode="json"), "revision": result["revision"], "updated_at": result["updated_at"]}

    async def update_catalog(self, principal: AuthenticatedPrincipal, gateway: Any, workspace_id: str, body: UpdateTeacherCatalog) -> dict[str, Any]:
        self.require_teacher(principal, workspace_id)
        value = TeacherCatalog(workspace_id=workspace_id, **body.model_dump())
        self._validate_blueprint_links(value)
        catalog = value.model_dump(mode="json")
        result = await gateway.update_teaching_catalog(principal, workspace_id, catalog)
        return {"catalog": catalog, "revision": result["revision"], "updated_at": result["updated_at"]}

    @staticmethod
    def _catalog_point(catalog: TeacherCatalog, knowledge_point_id: str) -> tuple[Any, Any]:
        for topic in catalog.topics:
            for point in topic.knowledge_points:
                if point.id == knowledge_point_id:
                    return topic, point
        raise FileNotFoundError(knowledge_point_id)

    @staticmethod
    def _timestamp(value: Any) -> str | None:
        return value.isoformat() if hasattr(value, "isoformat") else value

    @classmethod
    def _teacher_book_page(
        cls,
        workspace_id: str,
        topic: Any,
        point: Any,
        row: dict[str, Any] | None,
    ) -> dict[str, Any]:
        return TeacherBookPage(
            workspace_id=workspace_id,
            topic_id=topic.id,
            topic_name=topic.name,
            knowledge_point_id=point.id,
            title=point.name,
            draft_markdown=str(row.get("draft_markdown", "")) if row else "",
            published_markdown=row.get("published_markdown") if row else None,
            revision=int(row.get("revision", 0)) if row else 0,
            published_revision=(
                int(row["published_revision"])
                if row and row.get("published_revision") is not None
                else None
            ),
            updated_at=cls._timestamp(row.get("updated_at")) if row else None,
        ).model_dump(mode="json")

    async def teacher_book_navigation(self, principal: AuthenticatedPrincipal, gateway: Any, workspace_id: str) -> dict[str, Any]:
        self.require_teacher(principal, workspace_id, Permission.LEARNING_PROGRESS_READ_CLASSROOM)
        catalog = TeacherCatalog.model_validate(
            (await gateway.get_teaching_catalog(principal, workspace_id))["catalog"]
        )
        rows = await gateway.list_knowledge_pages(principal, workspace_id)
        pages = {str(row["knowledge_point_id"]): row for row in rows}
        items: list[dict[str, Any]] = []
        for topic in catalog.topics:
            for point in topic.knowledge_points:
                row = pages.get(point.id)
                item = TeacherBookNavigationItem(
                    topic_id=topic.id,
                    topic_name=topic.name,
                    knowledge_point_id=point.id,
                    title=point.name,
                    sort_order=point.sort_order,
                    topic_status=topic.status,
                    knowledge_point_status=point.status,
                    has_draft=bool(row and str(row.get("draft_markdown", "")).strip()),
                    has_published=bool(row and row.get("published_markdown") is not None),
                    revision=int(row.get("revision", 0)) if row else 0,
                    published_revision=(
                        int(row["published_revision"])
                        if row and row.get("published_revision") is not None
                        else None
                    ),
                )
                items.append(item.model_dump(mode="json"))
        return {"workspace_id": workspace_id, "items": items}

    async def teacher_book_page(self, principal: AuthenticatedPrincipal, gateway: Any, workspace_id: str, knowledge_point_id: str) -> dict[str, Any]:
        self.require_teacher(principal, workspace_id, Permission.LEARNING_PROGRESS_READ_CLASSROOM)
        catalog = TeacherCatalog.model_validate(
            (await gateway.get_teaching_catalog(principal, workspace_id))["catalog"]
        )
        topic, point = self._catalog_point(catalog, knowledge_point_id)
        row = await gateway.get_knowledge_page(principal, workspace_id, knowledge_point_id)
        return {"page": self._teacher_book_page(workspace_id, topic, point, row)}

    @staticmethod
    def _teacher_book_file(row: dict[str, Any]) -> dict[str, Any]:
        return TeacherBookFile(
            id=str(row["id"]),
            workspace_id=str(row["workspace_id"]),
            knowledge_point_id=str(row["knowledge_point_id"]),
            token=file_token(str(row["id"])),
            original_name=str(row["original_name"]),
            display_name=str(row["display_name"]),
            media_type=str(row["media_type"]),
            size_bytes=int(row["size_bytes"]),
            sha256=str(row["sha256"]),
            created_by=str(row["created_by"]),
            created_at=TeacherService._timestamp(row.get("created_at")),
            updated_at=TeacherService._timestamp(row.get("updated_at")),
        ).model_dump(mode="json")

    async def teacher_book_files(
        self,
        principal: AuthenticatedPrincipal,
        gateway: Any,
        workspace_id: str,
        knowledge_point_id: str,
    ) -> dict[str, Any]:
        self.require_teacher(principal, workspace_id, Permission.LEARNING_PROGRESS_READ_CLASSROOM)
        catalog = TeacherCatalog.model_validate(
            (await gateway.get_teaching_catalog(principal, workspace_id))["catalog"]
        )
        self._catalog_point(catalog, knowledge_point_id)
        rows = await gateway.list_knowledge_book_files(principal, workspace_id, knowledge_point_id)
        return {"items": [self._teacher_book_file(row) for row in rows]}

    async def create_teacher_book_file(
        self,
        principal: AuthenticatedPrincipal,
        gateway: Any,
        workspace_id: str,
        knowledge_point_id: str,
        *,
        original_name: str,
        display_name: str | None,
        media_type: str,
        content: bytes,
    ) -> dict[str, Any]:
        self.require_teacher(principal, workspace_id)
        catalog = TeacherCatalog.model_validate(
            (await gateway.get_teaching_catalog(principal, workspace_id))["catalog"]
        )
        self._catalog_point(catalog, knowledge_point_id)
        metadata = validate_knowledge_book_file(original_name, media_type, content)
        next_display_name = validate_knowledge_book_file_name(
            display_name or original_name, label="教材文件显示名"
        )
        row = await gateway.create_knowledge_book_file(
            principal,
            workspace_id,
            knowledge_point_id,
            original_name=str(metadata["original_name"]),
            display_name=next_display_name,
            media_type=str(metadata["media_type"]),
            content=content,
            created_by=principal.user_id,
        )
        return {"file": self._teacher_book_file(row)}

    async def update_teacher_book_file(
        self,
        principal: AuthenticatedPrincipal,
        gateway: Any,
        workspace_id: str,
        knowledge_point_id: str,
        file_id: str,
        body: UpdateTeacherBookFile,
    ) -> dict[str, Any]:
        self.require_teacher(principal, workspace_id)
        row = await gateway.get_knowledge_book_file(principal, workspace_id, file_id)
        if row is None or str(row["knowledge_point_id"]) != knowledge_point_id:
            raise FileNotFoundError(file_id)
        display_name = validate_knowledge_book_file_name(body.display_name, label="教材文件显示名")
        updated = await gateway.update_knowledge_book_file(
            principal, workspace_id, file_id, display_name=display_name
        )
        return {"file": self._teacher_book_file(updated)}

    async def replace_teacher_book_file_content(
        self,
        principal: AuthenticatedPrincipal,
        gateway: Any,
        workspace_id: str,
        knowledge_point_id: str,
        file_id: str,
        *,
        original_name: str,
        media_type: str,
        content: bytes,
    ) -> dict[str, Any]:
        self.require_teacher(principal, workspace_id)
        row = await gateway.get_knowledge_book_file(principal, workspace_id, file_id)
        if row is None or str(row["knowledge_point_id"]) != knowledge_point_id:
            raise FileNotFoundError(file_id)
        metadata = validate_knowledge_book_file(original_name, media_type, content)
        updated = await gateway.update_knowledge_book_file(
            principal,
            workspace_id,
            file_id,
            original_name=str(metadata["original_name"]),
            media_type=str(metadata["media_type"]),
            content=content,
        )
        return {"file": self._teacher_book_file(updated)}

    async def delete_teacher_book_file(
        self,
        principal: AuthenticatedPrincipal,
        gateway: Any,
        workspace_id: str,
        knowledge_point_id: str,
        file_id: str,
    ) -> None:
        self.require_teacher(principal, workspace_id)
        row = await gateway.get_knowledge_book_file(principal, workspace_id, file_id)
        if row is None or str(row["knowledge_point_id"]) != knowledge_point_id:
            raise FileNotFoundError(file_id)
        deleted = await gateway.delete_knowledge_book_file(principal, workspace_id, file_id)
        if not deleted:
            raise FileNotFoundError(file_id)

    @staticmethod
    def require_learning_book_read(
        principal: AuthenticatedPrincipal, workspace_id: str
    ) -> None:
        # A public textbook can be selected as the fallback for the caller's
        # workspace. The workspace passed by the caller is still scoped.
        principal.require_workspace(workspace_id)
        if principal.has_permission(Permission.LEARNING_CONTENT_READ_PUBLIC):
            return
        authorization_service.require(
            principal, Permission.LEARNING_CONTENT_READ_WORKSPACE, workspace_id=workspace_id
        )

    @staticmethod
    async def _resolve_published_workspace(gateway: Any, workspace_id: str, candidate_workspaces: list[str] | None = None) -> str:
        repo = getattr(gateway, "repository", None)
        find_fn = getattr(repo, "find_published_workspace", None)
        if callable(find_fn):
            resolved = await asyncio.to_thread(find_fn, workspace_id, candidate_workspaces)
            if resolved:
                return str(resolved)
        return workspace_id

    async def learning_book_navigation(self, principal: AuthenticatedPrincipal, gateway: Any, workspace_id: str) -> dict[str, Any]:
        self.require_learning_book_read(principal, workspace_id)
        target_ws = await self._resolve_published_workspace(gateway, workspace_id, list(principal.workspace_ids))
        catalog = TeacherCatalog.model_validate(
            (await gateway.get_published_teaching_catalog(principal, target_ws))["catalog"]
        )
        rows = await gateway.list_knowledge_pages(principal, target_ws)
        pages = {str(row["knowledge_point_id"]): row for row in rows}
        items: list[dict[str, Any]] = []
        for topic in catalog.topics:
            if topic.status != "enabled":
                continue
            for point in topic.knowledge_points:
                row = pages.get(point.id)
                if point.status != "enabled" or not row or row.get("published_markdown") is None:
                    continue
                items.append(
                    LearningBookNavigationItem(
                        topic_id=topic.id,
                        topic_name=topic.name,
                        knowledge_point_id=point.id,
                        title=point.name,
                        sort_order=point.sort_order,
                        revision=int(row["published_revision"]),
                    ).model_dump(mode="json")
                )
        return {"workspace_id": workspace_id, "items": items}

    async def learning_book_page(self, principal: AuthenticatedPrincipal, gateway: Any, workspace_id: str, knowledge_point_id: str) -> dict[str, Any]:
        self.require_learning_book_read(principal, workspace_id)
        target_ws = await self._resolve_published_workspace(gateway, workspace_id, list(principal.workspace_ids))
        catalog = TeacherCatalog.model_validate(
            (await gateway.get_published_teaching_catalog(principal, target_ws))["catalog"]
        )
        topic, point = self._catalog_point(catalog, knowledge_point_id)
        if topic.status != "enabled" or point.status != "enabled":
            raise FileNotFoundError(knowledge_point_id)
        row = await gateway.get_published_knowledge_page(principal, target_ws, knowledge_point_id)
        if row is None:
            raise FileNotFoundError(knowledge_point_id)
        files = [
            LearningBookFile(
                id=str(file["id"]),
                token=file_token(str(file["id"])),
                original_name=str(file["original_name"]),
                display_name=str(file["display_name"]),
                media_type=str(file["media_type"]),
                size_bytes=int(file["size_bytes"]),
                sha256=str(file["sha256"]),
                preview_url=(
                    f"/api/v1/learning/book/{quote(workspace_id, safe='')}/files/"
                    f"{quote(str(file['id']), safe='')}"
                ),
                download_url=(
                    f"/api/v1/learning/book/{quote(workspace_id, safe='')}/files/"
                    f"{quote(str(file['id']), safe='')}/download"
                ),
            )
            for file in await gateway.list_published_knowledge_book_files(
                principal, target_ws, knowledge_point_id
            )
        ]
        page = LearningBookPage(
            workspace_id=workspace_id,
            topic_id=topic.id,
            topic_name=topic.name,
            knowledge_point_id=point.id,
            title=point.name,
            content_markdown=str(row["published_markdown"]),
            revision=int(row["published_revision"] or row["revision"]),
            files=files,
        )
        return {"page": page.model_dump(mode="json")}

    async def learning_book_file(
        self,
        principal: AuthenticatedPrincipal,
        gateway: Any,
        workspace_id: str,
        file_id: str,
    ) -> dict[str, Any]:
        self.require_learning_book_read(principal, workspace_id)
        target_ws = await self._resolve_published_workspace(gateway, workspace_id, list(principal.workspace_ids))
        row = await gateway.get_published_knowledge_book_file(principal, target_ws, file_id)
        if row is None:
            raise FileNotFoundError(file_id)
        catalog = TeacherCatalog.model_validate(
            (await gateway.get_published_teaching_catalog(principal, target_ws))["catalog"]
        )
        try:
            topic, point = self._catalog_point(catalog, str(row["knowledge_point_id"]))
        except FileNotFoundError as error:
            raise FileNotFoundError(file_id) from error
        if topic.status != "enabled" or point.status != "enabled":
            raise FileNotFoundError(file_id)
        page = await gateway.get_published_knowledge_page(
            principal, target_ws, str(row["knowledge_point_id"])
        )
        if page is None:
            raise FileNotFoundError(file_id)
        return row

    async def knowledge_book_asset(
        self,
        principal: AuthenticatedPrincipal,
        gateway: Any,
        workspace_id: str,
        asset_path: str,
    ) -> dict[str, Any]:
        if "\\" in asset_path or "\x00" in asset_path or not asset_path.startswith("assets/"):
            raise FileNotFoundError(asset_path)
        parts = asset_path.split("/")
        if any(part in {"", ".", ".."} for part in parts):
            raise FileNotFoundError(asset_path)
        self.require_learning_book_read(principal, workspace_id)
        target_ws = await self._resolve_published_workspace(gateway, workspace_id, list(principal.workspace_ids))
        catalog = TeacherCatalog.model_validate(
            (await gateway.get_published_teaching_catalog(principal, target_ws))["catalog"]
        )
        visible_point_ids = {
            point.id
            for topic in catalog.topics
            if topic.status == "enabled"
            for point in topic.knowledge_points
            if point.status == "enabled"
        }
        asset_marker = f"/assets/{quote(asset_path, safe='/')}"
        rows = await gateway.list_knowledge_pages(principal, target_ws)
        if not any(
            str(row.get("knowledge_point_id")) in visible_point_ids
            and row.get("published_markdown") is not None
            and asset_marker in str(row["published_markdown"])
            for row in rows
        ):
            raise FileNotFoundError(asset_path)
        asset = await gateway.get_knowledge_book_asset(principal, target_ws, asset_path)
        if asset is None:
            raise FileNotFoundError(asset_path)
        return asset

    @staticmethod
    def _prepare_teacher_book_content(
        workspace_id: str,
        knowledge_point_id: str,
        file_name: str,
        content_markdown: str,
        asset_inputs: list[TeacherBookAssetInput],
    ) -> tuple[TeacherBookImportPreview, str, list[dict[str, Any]]]:
        normalized = normalize_teacher_markdown(file_name, content_markdown)
        uploaded_assets: dict[str, tuple[str, bytes]] = {}
        for item in asset_inputs:
            asset_path = _safe_zip_path(item.asset_path)
            if not asset_path.startswith("assets/"):
                raise ValueError("单篇 Markdown 的图片资源必须位于 assets/ 目录")
            suffix = posixpath.splitext(asset_path)[1].lower()
            expected_media_type = ALLOWED_ASSET_TYPES.get(suffix)
            if expected_media_type is None or item.media_type != expected_media_type:
                raise ValueError(f"不支持的教材图片资源：{asset_path}")
            if asset_path in uploaded_assets:
                raise ValueError(f"教材图片资源路径重复：{asset_path}")
            try:
                content = base64.b64decode(item.content_base64, validate=True)
            except (binascii.Error, ValueError) as error:
                raise ValueError(f"教材图片资源编码无效：{asset_path}") from error
            if not content or len(content) > MAX_ASSET_BYTES:
                raise ValueError(f"图片资源不能超过 5 MB：{asset_path}")
            uploaded_assets[asset_path] = (item.media_type, content)

        rewritten, _image_warnings, referenced_assets = _rewrite_local_images(
            normalized.content_markdown,
            file_name="page.md",
            files=set(uploaded_assets),
            workspace_id=workspace_id,
            knowledge_point_id=knowledge_point_id,
        )
        assets = [
            {
                "asset_path": _scoped_asset_path(knowledge_point_id, source_path),
                "media_type": uploaded_assets[source_path][0],
                "content": uploaded_assets[source_path][1],
                "sha256": hashlib.sha256(uploaded_assets[source_path][1]).hexdigest(),
            }
            for source_path in referenced_assets
        ]
        return normalized, rewritten, assets

    async def update_teacher_book_page(self, principal: AuthenticatedPrincipal, gateway: Any, workspace_id: str, knowledge_point_id: str, body: UpdateTeacherBookPage) -> dict[str, Any]:
        self.require_teacher(principal, workspace_id)
        catalog = TeacherCatalog.model_validate(
            (await gateway.get_teaching_catalog(principal, workspace_id))["catalog"]
        )
        topic, point = self._catalog_point(catalog, knowledge_point_id)
        normalized, rewritten, assets = self._prepare_teacher_book_content(
            workspace_id,
            knowledge_point_id,
            "page.md",
            body.content_markdown,
            body.assets,
        )
        rows = await gateway.apply_knowledge_book_import(
            principal,
            workspace_id,
            [{
                "knowledge_point_id": knowledge_point_id,
                "expected_revision": body.expected_revision,
                "content_markdown": rewritten,
            }],
            assets,
            file_refs={knowledge_point_id: extract_knowledge_book_file_ids(rewritten)},
        )
        return {
            "page": self._teacher_book_page(workspace_id, topic, point, rows[0]),
            "warnings": normalized.warnings,
        }

    async def publish_teacher_book_page(self, principal: AuthenticatedPrincipal, gateway: Any, workspace_id: str, knowledge_point_id: str, body: PublishTeacherBookPage) -> dict[str, Any]:
        self.require_teacher(principal, workspace_id)
        catalog = TeacherCatalog.model_validate(
            (await gateway.get_teaching_catalog(principal, workspace_id))["catalog"]
        )
        topic, point = self._catalog_point(catalog, knowledge_point_id)
        current = await gateway.get_knowledge_page(principal, workspace_id, knowledge_point_id)
        if current is None:
            raise ValueError("教材页面尚未保存草稿")
        row = await gateway.publish_knowledge_page(
            principal,
            workspace_id,
            knowledge_point_id,
            expected_revision=body.expected_revision,
            published_file_ids=extract_knowledge_book_file_ids(str(current.get("draft_markdown", ""))),
        )
        return {"page": self._teacher_book_page(workspace_id, topic, point, row)}

    async def preview_teacher_book_import(self, principal: AuthenticatedPrincipal, workspace_id: str, body: TeacherBookImportPreviewRequest) -> dict[str, Any]:
        self.require_teacher(principal, workspace_id)
        return normalize_teacher_markdown(body.file_name, body.content_markdown).model_dump(mode="json")

    async def apply_teacher_book_import(self, principal: AuthenticatedPrincipal, gateway: Any, workspace_id: str, body: TeacherBookImportApplyRequest) -> dict[str, Any]:
        self.require_teacher(principal, workspace_id)
        catalog = TeacherCatalog.model_validate(
            (await gateway.get_teaching_catalog(principal, workspace_id))["catalog"]
        )
        topic, point = self._catalog_point(catalog, body.knowledge_point_id)
        normalized, rewritten, assets = self._prepare_teacher_book_content(
            workspace_id,
            body.knowledge_point_id,
            body.file_name,
            body.content_markdown,
            body.assets,
        )
        rows = await gateway.apply_knowledge_book_import(
            principal,
            workspace_id,
            [{
                "knowledge_point_id": body.knowledge_point_id,
                "expected_revision": body.expected_revision,
                "content_markdown": rewritten,
            }],
            assets,
            file_refs={body.knowledge_point_id: extract_knowledge_book_file_ids(rewritten)},
        )
        row = rows[0]
        return {
            "page": self._teacher_book_page(workspace_id, topic, point, row),
            "warnings": normalized.warnings,
        }

    @staticmethod
    def _decode_archive(value: str) -> bytes:
        try:
            archive = base64.b64decode(value, validate=True)
        except (binascii.Error, ValueError) as error:
            raise ValueError("教材压缩包编码无效") from error
        if not archive:
            raise ValueError("教材压缩包不能为空")
        return archive

    async def _teacher_book_archive_preview(
        self,
        principal: AuthenticatedPrincipal,
        gateway: Any,
        workspace_id: str,
        file_name: str,
        archive_base64: str,
    ) -> tuple[TeacherBookArchiveImportPreview, Any, Any]:
        self.require_teacher(principal, workspace_id)
        parsed = parse_teacher_book_archive(
            file_name,
            self._decode_archive(archive_base64),
            workspace_id=workspace_id,
        )
        catalog = TeacherCatalog.model_validate(
            (await gateway.get_teaching_catalog(principal, workspace_id))["catalog"]
        )
        rows = await gateway.list_knowledge_pages(principal, workspace_id)
        row_by_point = {str(row["knowledge_point_id"]): row for row in rows}
        catalog_points = {
            point.id: (topic, point)
            for topic in catalog.topics
            for point in topic.knowledge_points
        }
        items: list[TeacherBookArchiveItemPreview] = []
        imported_ids: set[str] = set()
        for archive_page in parsed.pages:
            target = catalog_points.get(archive_page.knowledge_point_id)
            if target is None:
                raise ValueError(f"Manifest 知识点不存在于当前教师目录：{archive_page.knowledge_point_id}")
            topic, point = target
            if topic.id != archive_page.topic_id:
                raise ValueError(
                    f"知识点 {archive_page.knowledge_point_id} 的主题 ID 与教师目录不一致"
                )
            row = row_by_point.get(point.id)
            current_content = str(row.get("draft_markdown", "")) if row else ""
            expected_revision = int(row.get("revision", 0)) if row else 0
            action = "create" if row is None else (
                "unchanged" if current_content == archive_page.content_markdown else "update"
            )
            warnings = list(archive_page.warnings)
            if archive_page.topic_name and archive_page.topic_name != topic.name:
                warnings.append("Manifest 中的主题名称与教师目录不同，已以教师目录名称为准")
            if archive_page.title and archive_page.title != point.name:
                warnings.append("Manifest 中的知识点名称与教师目录不同，已以教师目录名称为准")
            items.append(
                TeacherBookArchiveItemPreview(
                    topic_id=topic.id,
                    knowledge_point_id=point.id,
                    title=point.name,
                    file_name=archive_page.file_name,
                    action=action,
                    expected_revision=expected_revision,
                    current_markdown=current_content,
                    content_markdown=archive_page.content_markdown,
                    removed_frameworks=archive_page.removed_frameworks,
                    warnings=warnings,
                )
            )
            imported_ids.add(point.id)

        omitted = [
            point.id
            for topic in catalog.topics
            for point in topic.knowledge_points
            if point.id not in imported_ids
        ]
        warnings = []
        if omitted:
            warnings.append(f"本次包未更新 {len(omitted)} 个目录知识点，现有草稿不会被删除")
        preview = TeacherBookArchiveImportPreview(
            file_name=file_name,
            format_version=parsed.format_version,
            title=parsed.title,
            items=items,
            asset_paths=[asset.path for asset in parsed.assets],
            omitted_knowledge_points=omitted,
            warnings=warnings,
        )
        return preview, parsed, catalog

    async def preview_teacher_book_archive_import(
        self,
        principal: AuthenticatedPrincipal,
        gateway: Any,
        workspace_id: str,
        body: TeacherBookArchiveImportPreviewRequest,
    ) -> dict[str, Any]:
        preview, _parsed, _catalog = await self._teacher_book_archive_preview(
            principal, gateway, workspace_id, body.file_name, body.archive_base64
        )
        return preview.model_dump(mode="json")

    async def apply_teacher_book_archive_import(
        self,
        principal: AuthenticatedPrincipal,
        gateway: Any,
        workspace_id: str,
        body: TeacherBookArchiveImportApplyRequest,
    ) -> dict[str, Any]:
        preview, parsed, catalog = await self._teacher_book_archive_preview(
            principal, gateway, workspace_id, body.file_name, body.archive_base64
        )
        expected_by_point = body.expected_revisions
        missing_revisions = [
            item.knowledge_point_id
            for item in preview.items
            if item.action != "unchanged" and item.knowledge_point_id not in expected_by_point
        ]
        if missing_revisions:
            raise ValueError(f"教材批量导入缺少版本号：{', '.join(missing_revisions)}")
        pages = [
            {
                "knowledge_point_id": item.knowledge_point_id,
                "expected_revision": int(expected_by_point[item.knowledge_point_id]),
                "content_markdown": item.content_markdown,
            }
            for item in preview.items
            if item.action != "unchanged"
        ]
        assets = [
            {
                "asset_path": asset.path,
                "media_type": asset.media_type,
                "content": asset.content,
                "sha256": hashlib.sha256(asset.content).hexdigest(),
            }
            for asset in parsed.assets
        ]
        rows = await gateway.apply_knowledge_book_import(
            principal,
            workspace_id,
            pages,
            assets,
            file_refs={
                str(page["knowledge_point_id"]): extract_knowledge_book_file_ids(
                    str(page["content_markdown"])
                )
                for page in pages
            },
        )
        points = {
            point.id: (topic, point)
            for topic in catalog.topics
            for point in topic.knowledge_points
        }
        return {
            "pages": [
                self._teacher_book_page(workspace_id, points[str(row["knowledge_point_id"])][0], points[str(row["knowledge_point_id"])][1], row)
                for row in rows
                if row is not None
            ],
            "asset_paths": [asset.path for asset in parsed.assets],
            "applied_count": len(rows),
        }

    @staticmethod
    def _validate_blueprint_links(catalog: TeacherCatalog) -> None:
        points = {
            (topic.id, point.id): point
            for topic in catalog.topics
            for point in topic.knowledge_points
        }
        exercise_ids = {blueprint.id: blueprint for blueprint in catalog.exercise_blueprints}
        for blueprint in [*catalog.exercise_blueprints, *catalog.review_blueprints, *catalog.guided_blueprints]:
            point = points.get((blueprint.topic_id, blueprint.knowledge_point_id))
            if point is None:
                raise ValueError("蓝图必须关联其所属主题中的一个知识点")
            if blueprint.status == "enabled" and not isinstance(blueprint, GuidedBlueprint):
                if blueprint.question_type not in point.question_types:
                    raise ValueError("蓝图题型必须是其知识点已启用的题型")
                if not blueprint.rubric:
                    raise ValueError("启用蓝图前必须至少配置一个评分标准")
                for point in blueprint.rubric:
                    criterion = str(point.get("criterion", "")).strip()
                    try:
                        weight = float(point.get("weight", 0))
                    except (TypeError, ValueError):
                        weight = 0
                    if not criterion or weight <= 0:
                        raise ValueError("启用蓝图的每个评分标准都必须填写内容并设置正权重")
        for blueprint in catalog.review_blueprints:
            if blueprint.exercise_blueprint_id is None:
                continue
            target = exercise_ids.get(blueprint.exercise_blueprint_id)
            if target is None or (target.topic_id, target.knowledge_point_id) != (blueprint.topic_id, blueprint.knowledge_point_id):
                raise ValueError("复习蓝图关联的练习蓝图必须属于同一主题和知识点")

    async def upsert_exercise_blueprint(self, principal: AuthenticatedPrincipal, gateway: Any, workspace_id: str, blueprint: ExerciseBlueprint) -> dict[str, Any]:
        self.require_teacher(principal, workspace_id)
        current = await gateway.get_teaching_catalog(principal, workspace_id)
        catalog = TeacherCatalog.model_validate(current["catalog"])
        items = [item for item in catalog.exercise_blueprints if item.id != blueprint.id]
        updated = UpdateTeacherCatalog(
            topics=catalog.topics, exercise_blueprints=[*items, blueprint], review_blueprints=catalog.review_blueprints, guided_blueprints=catalog.guided_blueprints,
        )
        return await self.update_catalog(principal, gateway, workspace_id, updated)

    async def upsert_review_blueprint(self, principal: AuthenticatedPrincipal, gateway: Any, workspace_id: str, blueprint: ReviewBlueprint) -> dict[str, Any]:
        self.require_teacher(principal, workspace_id)
        current = await gateway.get_teaching_catalog(principal, workspace_id)
        catalog = TeacherCatalog.model_validate(current["catalog"])
        items = [item for item in catalog.review_blueprints if item.id != blueprint.id]
        updated = UpdateTeacherCatalog(
            topics=catalog.topics, exercise_blueprints=catalog.exercise_blueprints, review_blueprints=[*items, blueprint], guided_blueprints=catalog.guided_blueprints,
        )
        return await self.update_catalog(principal, gateway, workspace_id, updated)

    async def upsert_guided_blueprint(self, principal: AuthenticatedPrincipal, gateway: Any, workspace_id: str, blueprint: GuidedBlueprint) -> dict[str, Any]:
        self.require_teacher(principal, workspace_id)
        current = await gateway.get_teaching_catalog(principal, workspace_id)
        catalog = TeacherCatalog.model_validate(current["catalog"])
        items = [item for item in catalog.guided_blueprints if item.id != blueprint.id]
        updated = UpdateTeacherCatalog(
            topics=catalog.topics, exercise_blueprints=catalog.exercise_blueprints,
            review_blueprints=catalog.review_blueprints, guided_blueprints=[*items, blueprint],
        )
        return await self.update_catalog(principal, gateway, workspace_id, updated)

    async def delete_blueprint(self, principal: AuthenticatedPrincipal, gateway: Any, workspace_id: str, blueprint_id: str, *, kind: str) -> dict[str, Any]:
        self.require_teacher(principal, workspace_id)
        current = await gateway.get_teaching_catalog(principal, workspace_id)
        catalog = TeacherCatalog.model_validate(current["catalog"])
        body = UpdateTeacherCatalog(
            topics=catalog.topics,
            exercise_blueprints=[item for item in catalog.exercise_blueprints if item.id != blueprint_id] if kind == "exercise" else catalog.exercise_blueprints,
            review_blueprints=[item for item in catalog.review_blueprints if item.id != blueprint_id] if kind == "review" else catalog.review_blueprints,
            guided_blueprints=[item for item in catalog.guided_blueprints if item.id != blueprint_id] if kind == "guided" else catalog.guided_blueprints,
        )
        return await self.update_catalog(principal, gateway, workspace_id, body)

    async def analytics_population(self, principal, gateway, workspace_id, classroom_id=None):
        self.require_teacher(principal, workspace_id, Permission.LEARNING_PROGRESS_READ_CLASSROOM)
        scope_reader = getattr(gateway.repository, "teacher_analytics_scope", None)
        if classroom_id and not callable(scope_reader):
            raise AccessDeniedError("当前数据源不支持班级筛选")
        if callable(scope_reader):
            if classroom_id == "everyone":
                if not principal.is_admin:
                    raise AccessDeniedError("Only developers can view everyone")
                student_user_ids = await asyncio.to_thread(gateway.repository.list_active_user_ids)
                data_scope = {"mode": "all_users", "label": "所有人", "classroom_count": None}
                scope_message = "所有有效账号的学习数据。"
            else:
                try:
                    selected = await asyncio.to_thread(scope_reader, principal.user_id, classroom_id=classroom_id, all_classrooms=principal.is_admin)
                except ValueError as error:
                    raise AccessDeniedError("无权查看该班级的统计") from error
                student_user_ids = set(selected["student_user_ids"])
                classrooms = int(selected["classroom_count"])
                data_scope = {"mode": "classroom_students", "label": "所选班级的学生" if classroom_id else "所有班级的学生" if principal.is_admin else "我所任教班级的学生", "classroom_count": classrooms}
                scope_message = ("你还没有关联任教班级。请先在班级管理中建班或加入任教班级。" if classrooms == 0
                                 else "任教班级还没有有效学生成员，审核学生入班后再刷新统计。" if not student_user_ids else "")
            read_scope = {"workspace_id": None, "analytics_student_ids": student_user_ids}
        else:
            # The local SQLite preview retains its explicit workspace boundary.
            student_user_ids = await asyncio.to_thread(gateway.repository.list_student_user_ids)
            data_scope = {"mode": "workspace", "label": "当前学习空间", "classroom_count": None}
            scope_message = ""
            read_scope = {"workspace_id": workspace_id}
        data_scope.update(student_count=len(student_user_ids), update_policy="on_refresh", message=scope_message)
        return student_user_ids, read_scope, data_scope

    async def analytics(
        self,
        principal: AuthenticatedPrincipal,
        gateway: Any,
        workspace_id: str,
        days: int = 30,
        *,
        classroom_id: str | None = None,
        period_start=None,
        period_end=None,
    ) -> dict[str, Any]:
        self.require_teacher(
            principal, workspace_id, Permission.LEARNING_PROGRESS_READ_CLASSROOM
        )
        period_days = max(1, days)
        period_end = period_end or analytics_today(settings.NLP_AGENT_ANALYTICS_TIMEZONE)
        period_start = period_start or period_end - timedelta(days=period_days - 1)
        period_days = max(1, (period_end - period_start).days + 1)
        monthly_start = period_end.replace(day=1)
        for _ in range(4):
            monthly_start = (monthly_start - timedelta(days=1)).replace(day=1)
        previous_start = period_start - timedelta(days=period_days)
        analytics_start = min(period_start, previous_start, monthly_start)
        monthly_since = datetime.combine(analytics_start, datetime.min.time(), tzinfo=timezone.utc).isoformat()
        since = datetime.combine(period_start, datetime.min.time(), tzinfo=timezone.utc).isoformat()
        catalog = (await asyncio.to_thread(gateway.repository.get_teaching_catalog, workspace_id))["catalog"]
        student_user_ids, read_scope, data_scope = await self.analytics_population(principal, gateway, workspace_id, classroom_id)
        monthly_question_rows = await asyncio.to_thread(gateway.repository.list_question_turns, **read_scope, since=monthly_since, timezone_name=settings.NLP_AGENT_ANALYTICS_TIMEZONE)
        question_rows = [
            row for row in monthly_question_rows
            if row.get("day") and period_start.isoformat() <= str(row["day"])[:10] <= period_end.isoformat()
        ]
        guided_rows = await asyncio.to_thread(gateway.repository.guided_session_stats, **read_scope, since=since)
        analysis_until = datetime.combine(period_end + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc).isoformat()
        # One broad evidence/criterion fetch feeds both the overview (sliced to
        # the period just below) and the learning-analysis diagnostics (which
        # also need the preceding window and month-trend history).  This halves
        # the read-model queries for the page.  Each returns (rows, truncated)
        # so a silently dropped tail of old rows can be surfaced.
        analysis_evidence_rows, evidence_truncated = await asyncio.to_thread(
            gateway.repository.exercise_evidence_stats,
            **read_scope,
            since=monthly_since,
            until=analysis_until,
        )
        analysis_criterion_rows, criterion_truncated = await asyncio.to_thread(
            gateway.repository.exercise_criterion_stats,
            **read_scope,
            since=monthly_since,
            until=analysis_until,
        )
        evidence_rows = filter_period_rows(analysis_evidence_rows, period_start, period_end)
        criterion_rows = filter_period_rows(analysis_criterion_rows, period_start, period_end)
        result = build_analytics(
            question_rows, evidence_rows, criterion_rows, guided_rows, catalog,
            period_days=period_days,
            period_start=period_start,
            period_end=period_end,
            student_user_ids=student_user_ids,
        )
        monthly_statistics = build_monthly_analytics(
            monthly_question_rows,
            catalog,
            period_end=period_end,
            student_user_ids=student_user_ids,
        )
        learning_analysis = build_learning_analysis(
            question_rows,
            analysis_evidence_rows,
            analysis_criterion_rows,
            catalog,
            period_start=period_start,
            period_end=period_end,
            student_user_ids=student_user_ids,
        )
        return {
            "workspace_id": workspace_id,
            "period_days": period_days,
            "data_scope": data_scope,
            "monthly_statistics": monthly_statistics,
            "learning_analysis": learning_analysis,
            "truncated": evidence_truncated or criterion_truncated,
            "data_completeness": {
                "complete": not (evidence_truncated or criterion_truncated),
                "evidence_truncated": evidence_truncated,
                "criterion_truncated": criterion_truncated,
                "message": (
                    "统计达到数据读取上限，更早的历史记录未能全部纳入分析；"
                    "当前周期的数据完整，但上期对比与历史趋势可能不完整。"
                    if (evidence_truncated or criterion_truncated)
                    else None
                ),
            },
            **result,
        }

    async def ai_analysis(
        self,
        principal: AuthenticatedPrincipal,
        gateway: Any,
        workspace_id: str,
        body: TeacherAIAnalysisRequest,
        *,
        model_factory: Callable[[dict[str, Any]], Any] | None = None,
    ) -> dict[str, Any]:
        """Generate a cached, evidence-bound DeepSeek report on demand."""
        self.require_teacher(principal, workspace_id, Permission.LEARNING_PROGRESS_READ_CLASSROOM)
        end = body.end_date or datetime.now(timezone.utc).date()
        requested_days = max(1, body.period_days or 30)
        start = body.start_date or end - timedelta(days=requested_days - 1)
        overview = await self.analytics(
            principal,
            gateway,
            workspace_id,
            max(1, (end - start).days + 1),
            classroom_id=body.classroom_id,
            period_start=start,
            period_end=end,
        )
        material = build_ai_analysis_material(
            overview,
            course_id=body.course_id,
            content_scope=body.content_scope,
        )
        repository = getattr(gateway, "repository", None)
        question_reader = getattr(repository, "question_activity", None)
        if callable(question_reader):
            users, _, _ = await self.analytics_population(principal, gateway, workspace_id, body.classroom_id)
            activity = await asyncio.to_thread(question_reader, student_user_ids=users,
                start_date=body.question_start_date or start, end_date=body.question_end_date or end,
                timezone_name=settings.NLP_AGENT_ANALYTICS_TIMEZONE, page_size=20, search=body.question_search.strip())
            activity["search"] = body.question_search.strip()
            material["question_evidence"] = build_question_evidence(activity)
        data_version = hashlib.sha256(
            json.dumps(material, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()[:16]
        cache_key = ":".join(
            [
                principal.user_id,
                str(overview.get("data_scope", {}).get("mode", "workspace")),
                workspace_id,
                body.classroom_id or "merged",
                body.course_id,
                body.content_scope,
                start.isoformat(),
                end.isoformat(),
                data_version,
            ]
        )
        if not body.force_refresh:
            cached = learning_analysis_ai_cache.get(cache_key)
            if cached is not None:
                cached["cache_hit"] = True
                return cached

        if model_factory is None:
            generated = await generate_ai_analysis(material)
        else:
            generated = await generate_ai_analysis(
                material,
                model=model_factory(material),
            )
        response = {
            **generated,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "model": "DeepSeek",
            "model_id": generated.get("model_id"),
            "cache_hit": False,
            "scope": overview["learning_analysis"]["scope"],
            "course_id": body.course_id,
            "content_scope": body.content_scope,
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "data_version": data_version,
            "question_scope": {key: value for key, value in (material.get("question_evidence") or {}).items() if key != "sources"},
        }
        if generated.get("status") == "completed":
            learning_analysis_ai_cache.set(cache_key, response)
        return response


teacher_service = TeacherService()
