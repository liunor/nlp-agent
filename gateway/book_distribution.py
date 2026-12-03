"""Shared cross-workspace knowledge-book cloning and URL/ID remapping helpers."""

from __future__ import annotations

import copy
import hashlib
import re
import uuid
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import quote, unquote

_BOOK_DISTRIBUTE_NAMESPACE = uuid.UUID("a4b8f19c-4c3a-4d72-9b1f-7e5f2e61d301")
_ASSET_URL_RE = re.compile(r"/api/v1/learning/book/([^/]+)/assets/(assets/[^)\s\"']+)")
_FILE_TOKEN_RE = re.compile(
    r"book-file:([0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12})",
    re.IGNORECASE,
)

MAX_TOPICS_PER_CATALOG = 100
MAX_POINTS_PER_TOPIC = 100
MAX_BLUEPRINTS_PER_KIND = 100


def derived_book_id(
    kind: str,
    source_workspace_id: str,
    target_workspace_id: str,
    source_id: str,
) -> str:
    """Derive a globally unique, deterministic 36-char UUID v5 for cloned book entities."""
    return str(
        uuid.uuid5(
            _BOOK_DISTRIBUTE_NAMESPACE,
            f"{kind}:{source_workspace_id}:{target_workspace_id}:{source_id}",
        )
    )


def _asset_namespace(knowledge_point_id: str) -> str:
    return hashlib.sha256(knowledge_point_id.encode("utf-8")).hexdigest()[:24]


def _target_asset_path(
    src_point_id: str,
    dst_point_id: str,
    src_asset_path: str,
) -> str:
    old_ns = _asset_namespace(src_point_id)
    new_ns = _asset_namespace(dst_point_id)
    scoped_prefix = f"assets/pages/{old_ns}/"
    if src_asset_path.startswith(scoped_prefix):
        suffix = src_asset_path.removeprefix(scoped_prefix)
    elif src_asset_path.startswith("assets/pages/"):
        suffix = src_asset_path.removeprefix("assets/pages/")
    else:
        suffix = src_asset_path.removeprefix("assets/")
    return f"assets/pages/{new_ns}/{suffix}"


@dataclass(frozen=True)
class SelectedSourceTopic:
    topic: dict[str, Any]
    points: list[tuple[dict[str, Any], str]]


@dataclass(frozen=True)
class WorkspaceDistributionPlan:
    source_workspace_id: str
    target_workspace_id: str
    mode: Literal["merge", "replace"]
    next_catalog: dict[str, Any]
    page_writes: list[dict[str, Any]]
    asset_writes: list[dict[str, Any]]
    file_writes: list[dict[str, Any]]
    summary: dict[str, int]


def select_source_topics(
    source_catalog: dict[str, Any],
    source_pages_by_point: dict[str, dict[str, Any]],
    *,
    topic_ids: list[str] | None = None,
    source_scope: Literal["published", "draft"] = "published",
) -> list[SelectedSourceTopic]:
    """Resolve and validate the distributable topics and point markdowns from source."""
    raw_topics = list(source_catalog.get("topics", []))
    by_id = {str(topic["id"]): topic for topic in raw_topics}
    if topic_ids is not None:
        ordered_topics: list[dict[str, Any]] = []
        seen: set[str] = set()
        for raw_id in topic_ids:
            topic_id = str(raw_id)
            if topic_id in seen:
                continue
            topic = by_id.get(topic_id)
            if topic is None:
                raise ValueError(f"未找到要下发的主题：{topic_id}")
            seen.add(topic_id)
            ordered_topics.append(topic)
    else:
        ordered_topics = [
            topic for topic in raw_topics if topic.get("status", "enabled") == "enabled"
        ]

    selected: list[SelectedSourceTopic] = []
    for topic in ordered_topics:
        if topic_ids is None and topic.get("status", "enabled") != "enabled":
            continue
        point_entries: list[tuple[dict[str, Any], str]] = []
        for point in topic.get("knowledge_points", []):
            if point.get("status", "enabled") != "enabled":
                continue
            page = source_pages_by_point.get(str(point["id"]))
            if source_scope == "published":
                published = page.get("published_markdown") if page else None
                if published is None or not str(published).strip():
                    continue
                markdown = str(published)
            else:
                draft = str(page.get("draft_markdown", "")) if page else ""
                published = str(page.get("published_markdown") or "") if page else ""
                fallback = str(point.get("markdown", ""))
                markdown = draft if draft.strip() else (published if published.strip() else fallback)
            point_entries.append((point, markdown))
        if point_entries:
            selected.append(SelectedSourceTopic(topic=topic, points=point_entries))

    if not selected:
        if source_scope == "published":
            raise ValueError("所选主题下暂无已发布的教材内容，请先发布知识点或切换为“包含未发布草稿”")
        raise ValueError("所选主题下没有可下发的启用知识点")
    return selected


def rewrite_distributed_markdown(
    markdown: str,
    *,
    source_workspace_id: str,
    target_workspace_id: str,
    source_point_id: str,
    target_point_id: str,
    source_assets_by_path: dict[str, dict[str, Any]],
    source_files_by_id: dict[str, dict[str, Any]],
) -> tuple[str, dict[str, str], list[str]]:
    """Rewrite workspace-scoped asset URLs and book-file links for the target workspace."""
    asset_path_map: dict[str, str] = {}
    referenced_source_file_ids: list[str] = []
    seen_files: set[str] = set()

    def replace_asset(match: re.Match[str]) -> str:
        raw_ws = unquote(match.group(1))
        decoded_asset_path = unquote(match.group(2))
        if decoded_asset_path not in source_assets_by_path and raw_ws != source_workspace_id:
            return match.group(0)
        if decoded_asset_path not in source_assets_by_path:
            return match.group(0)
        dst_asset_path = asset_path_map.get(decoded_asset_path)
        if dst_asset_path is None:
            dst_asset_path = _target_asset_path(
                source_point_id, target_point_id, decoded_asset_path
            )
            asset_path_map[decoded_asset_path] = dst_asset_path
        return (
            f"/api/v1/learning/book/{quote(target_workspace_id, safe='')}"
            f"/assets/{quote(dst_asset_path, safe='/')}"
        )

    def replace_file_token(match: re.Match[str]) -> str:
        old_file_id = match.group(1).lower()
        file_row = source_files_by_id.get(old_file_id)
        if file_row is None or str(file_row.get("knowledge_point_id")) != source_point_id:
            return match.group(0)
        if old_file_id not in seen_files:
            seen_files.add(old_file_id)
            referenced_source_file_ids.append(old_file_id)
        new_file_id = derived_book_id(
            "file", source_workspace_id, target_workspace_id, old_file_id
        )
        return f"book-file:{new_file_id}"

    rewritten = _ASSET_URL_RE.sub(replace_asset, markdown or "")
    rewritten = _FILE_TOKEN_RE.sub(replace_file_token, rewritten)
    return rewritten, asset_path_map, referenced_source_file_ids


def _remap_blueprints(
    source_catalog: dict[str, Any],
    *,
    source_workspace_id: str,
    target_workspace_id: str,
    topic_id_map: dict[str, str],
    point_id_map: dict[str, str],
) -> dict[str, list[dict[str, Any]]]:
    exercise_id_map: dict[str, str] = {}
    remapped_exercise: list[dict[str, Any]] = []
    for raw in source_catalog.get("exercise_blueprints", []):
        src_topic_id = str(raw["topic_id"])
        src_point_id = str(raw.get("knowledge_point_id", ""))
        if src_topic_id not in topic_id_map or src_point_id not in point_id_map:
            continue
        old_id = str(raw["id"])
        new_id = derived_book_id("blueprint", source_workspace_id, target_workspace_id, old_id)
        exercise_id_map[old_id] = new_id
        item = copy.deepcopy(raw)
        item["id"] = new_id
        item["topic_id"] = topic_id_map[src_topic_id]
        item["knowledge_point_id"] = point_id_map[src_point_id]
        remapped_exercise.append(item)

    remapped_review: list[dict[str, Any]] = []
    for raw in source_catalog.get("review_blueprints", []):
        src_topic_id = str(raw["topic_id"])
        src_point_id = str(raw.get("knowledge_point_id", ""))
        if src_topic_id not in topic_id_map or src_point_id not in point_id_map:
            continue
        new_id = derived_book_id(
            "blueprint", source_workspace_id, target_workspace_id, str(raw["id"])
        )
        item = copy.deepcopy(raw)
        item["id"] = new_id
        item["topic_id"] = topic_id_map[src_topic_id]
        item["knowledge_point_id"] = point_id_map[src_point_id]
        linked_exercise = item.get("exercise_blueprint_id")
        if linked_exercise:
            item["exercise_blueprint_id"] = exercise_id_map.get(str(linked_exercise))
        remapped_review.append(item)

    remapped_guided: list[dict[str, Any]] = []
    for raw in source_catalog.get("guided_blueprints", []):
        src_topic_id = str(raw["topic_id"])
        src_point_id = str(raw.get("knowledge_point_id", ""))
        if src_topic_id not in topic_id_map or src_point_id not in point_id_map:
            continue
        new_id = derived_book_id(
            "blueprint", source_workspace_id, target_workspace_id, str(raw["id"])
        )
        item = copy.deepcopy(raw)
        item["id"] = new_id
        item["topic_id"] = topic_id_map[src_topic_id]
        item["knowledge_point_id"] = point_id_map[src_point_id]
        remapped_guided.append(item)

    return {
        "exercise_blueprints": remapped_exercise,
        "review_blueprints": remapped_review,
        "guided_blueprints": remapped_guided,
    }


def _merge_blueprints(
    existing_items: list[dict[str, Any]],
    incoming_items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    incoming_by_id = {str(item["id"]): item for item in incoming_items}
    merged: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for item in existing_items:
        item_id = str(item["id"])
        if item_id in incoming_by_id:
            merged.append(incoming_by_id[item_id])
        else:
            merged.append(item)
        seen_ids.add(item_id)
    for item in incoming_items:
        item_id = str(item["id"])
        if item_id not in seen_ids:
            merged.append(item)
            seen_ids.add(item_id)
    return merged


def build_workspace_distribution_plan(
    *,
    source_workspace_id: str,
    target_workspace_id: str,
    selected_topics: list[SelectedSourceTopic],
    source_catalog: dict[str, Any],
    source_assets_by_path: dict[str, dict[str, Any]],
    source_files_by_id: dict[str, dict[str, Any]],
    source_file_refs_by_point: dict[str, list[str]],
    target_catalog: dict[str, Any],
    mode: Literal["merge", "replace"],
    source_scope: Literal["published", "draft"],
    publish_immediately: bool,
    include_blueprints: bool,
    actor_user_id: str,
) -> WorkspaceDistributionPlan:
    """Build an atomic catalog/page/asset/file write plan for one target workspace."""
    topic_id_map: dict[str, str] = {}
    point_id_map: dict[str, str] = {}
    mapped_topics: list[dict[str, Any]] = []
    page_writes: list[dict[str, Any]] = []
    asset_writes_by_path: dict[str, dict[str, Any]] = {}
    file_writes_by_id: dict[str, dict[str, Any]] = {}

    for item in selected_topics:
        src_topic = item.topic
        src_topic_id = str(src_topic["id"])
        dst_topic_id = derived_book_id(
            "topic", source_workspace_id, target_workspace_id, src_topic_id
        )
        topic_id_map[src_topic_id] = dst_topic_id

        dst_points: list[dict[str, Any]] = []
        for point_idx, (src_point, src_markdown) in enumerate(item.points):
            src_point_id = str(src_point["id"])
            dst_point_id = derived_book_id(
                "point", source_workspace_id, target_workspace_id, src_point_id
            )
            point_id_map[src_point_id] = dst_point_id

            dst_point = {
                "id": dst_point_id,
                "name": str(src_point.get("name", "")),
                "markdown": str(src_point.get("markdown", "")),
                "status": str(src_point.get("status", "enabled")),
                "sort_order": point_idx,
            }
            if "question_types" in src_point and src_point["question_types"]:
                dst_point["question_types"] = list(src_point["question_types"])
            dst_points.append(dst_point)

            rewritten_md, asset_map, md_file_ids = rewrite_distributed_markdown(
                src_markdown,
                source_workspace_id=source_workspace_id,
                target_workspace_id=target_workspace_id,
                source_point_id=src_point_id,
                target_point_id=dst_point_id,
                source_assets_by_path=source_assets_by_path,
                source_files_by_id=source_files_by_id,
            )

            will_publish = bool(publish_immediately and rewritten_md.strip())
            for src_asset_path, dst_asset_path in asset_map.items():
                asset_row = source_assets_by_path.get(src_asset_path)
                if asset_row is None:
                    continue
                if source_scope == "published":
                    asset_bytes = asset_row.get("published_content")
                    if asset_bytes is None:
                        asset_bytes = asset_row.get("draft_content")
                else:
                    asset_bytes = asset_row.get("draft_content")
                    if asset_bytes is None:
                        asset_bytes = asset_row.get("published_content")
                if asset_bytes is None:
                    continue
                raw_bytes = bytes(asset_bytes)
                existing_asset = asset_writes_by_path.get(dst_asset_path)
                asset_writes_by_path[dst_asset_path] = {
                    "asset_path": dst_asset_path,
                    "media_type": str(asset_row["media_type"]),
                    "content": raw_bytes,
                    "sha256": str(
                        asset_row.get("sha256") or hashlib.sha256(raw_bytes).hexdigest()
                    ),
                    "publish": bool((existing_asset and existing_asset["publish"]) or will_publish),
                }

            ordered_src_file_ids = list(
                dict.fromkeys(
                    [
                        *md_file_ids,
                        *[
                            fid.lower()
                            for fid in source_file_refs_by_point.get(src_point_id, [])
                            if fid.lower() in source_files_by_id
                        ],
                    ]
                )
            )
            dst_file_ids: list[str] = []
            for old_fid in ordered_src_file_ids:
                file_row = source_files_by_id.get(old_fid)
                if file_row is None or str(file_row.get("knowledge_point_id")) != src_point_id:
                    continue
                new_fid = derived_book_id(
                    "file", source_workspace_id, target_workspace_id, old_fid
                )
                dst_file_ids.append(new_fid)
                if new_fid not in file_writes_by_id:
                    file_bytes = bytes(file_row["content"])
                    file_writes_by_id[new_fid] = {
                        "id": new_fid,
                        "knowledge_point_id": dst_point_id,
                        "original_name": str(file_row["original_name"]),
                        "display_name": str(file_row["display_name"]),
                        "media_type": str(file_row["media_type"]),
                        "content": file_bytes,
                        "sha256": str(
                            file_row.get("sha256") or hashlib.sha256(file_bytes).hexdigest()
                        ),
                        "created_by": str(file_row.get("created_by") or actor_user_id),
                    }

            page_writes.append(
                {
                    "knowledge_point_id": dst_point_id,
                    "markdown": rewritten_md,
                    "publish": will_publish,
                    "file_ids": dst_file_ids,
                }
            )

        mapped_topics.append(
            {
                "id": dst_topic_id,
                "name": str(src_topic.get("name", "")),
                "description": str(src_topic.get("description", "")),
                "status": str(src_topic.get("status", "enabled")),
                "knowledge_points": dst_points,
            }
        )

    existing_topics = list(target_catalog.get("topics", []))
    incoming_by_topic_id = {str(topic["id"]): topic for topic in mapped_topics}
    incoming_point_ids = set(point_id_map.values())
    existing_point_ids = {
        str(point["id"])
        for topic in existing_topics
        for point in topic.get("knowledge_points", [])
    }

    topics_created = 0
    topics_updated = 0
    if mode == "replace":
        next_topics = mapped_topics
        topics_created = len(mapped_topics)
        points_created = sum(len(topic["knowledge_points"]) for topic in mapped_topics)
        points_updated = 0
    else:
        points_created = sum(1 for pid in incoming_point_ids if pid not in existing_point_ids)
        points_updated = sum(1 for pid in incoming_point_ids if pid in existing_point_ids)
        next_topics = []
        seen_topic_ids: set[str] = set()
        for existing_topic in existing_topics:
            existing_tid = str(existing_topic["id"])
            if existing_tid in incoming_by_topic_id:
                incoming_topic = incoming_by_topic_id[existing_tid]
                incoming_pts = list(incoming_topic["knowledge_points"])
                extra_pts = [
                    copy.deepcopy(pt)
                    for pt in existing_topic.get("knowledge_points", [])
                    if str(pt["id"]) not in incoming_point_ids
                ]
                combined_pts = [
                    {**pt, "sort_order": idx}
                    for idx, pt in enumerate([*incoming_pts, *extra_pts])
                ]
                next_topics.append({**incoming_topic, "knowledge_points": combined_pts})
                topics_updated += 1
                seen_topic_ids.add(existing_tid)
            else:
                kept_pts = [
                    {**copy.deepcopy(pt), "sort_order": idx}
                    for idx, pt in enumerate(
                        pt
                        for pt in existing_topic.get("knowledge_points", [])
                        if str(pt["id"]) not in incoming_point_ids
                    )
                ]
                next_topics.append({**copy.deepcopy(existing_topic), "knowledge_points": kept_pts})
                seen_topic_ids.add(existing_tid)

        for incoming_topic in mapped_topics:
            if str(incoming_topic["id"]) not in seen_topic_ids:
                next_topics.append(incoming_topic)
                topics_created += 1

    if len(next_topics) > MAX_TOPICS_PER_CATALOG:
        raise ValueError(
            f"目标工作区 {target_workspace_id} 合并后主题数 ({len(next_topics)}) 超过上限 {MAX_TOPICS_PER_CATALOG}"
        )
    for topic in next_topics:
        if len(topic.get("knowledge_points", [])) > MAX_POINTS_PER_TOPIC:
            raise ValueError(
                f"主题“{topic.get('name', topic['id'])}”合并后知识点数超过上限 {MAX_POINTS_PER_TOPIC}"
            )

    if include_blueprints:
        remapped_blueprints = _remap_blueprints(
            source_catalog,
            source_workspace_id=source_workspace_id,
            target_workspace_id=target_workspace_id,
            topic_id_map=topic_id_map,
            point_id_map=point_id_map,
        )
        if mode == "replace":
            exercise_blueprints = remapped_blueprints["exercise_blueprints"]
            review_blueprints = remapped_blueprints["review_blueprints"]
            guided_blueprints = remapped_blueprints["guided_blueprints"]
        else:
            exercise_blueprints = _merge_blueprints(
                list(target_catalog.get("exercise_blueprints", [])),
                remapped_blueprints["exercise_blueprints"],
            )
            review_blueprints = _merge_blueprints(
                list(target_catalog.get("review_blueprints", [])),
                remapped_blueprints["review_blueprints"],
            )
            guided_blueprints = _merge_blueprints(
                list(target_catalog.get("guided_blueprints", [])),
                remapped_blueprints["guided_blueprints"],
            )
    elif mode == "replace":
        exercise_blueprints = []
        review_blueprints = []
        guided_blueprints = []
    else:
        exercise_blueprints = copy.deepcopy(list(target_catalog.get("exercise_blueprints", [])))
        review_blueprints = copy.deepcopy(list(target_catalog.get("review_blueprints", [])))
        guided_blueprints = copy.deepcopy(list(target_catalog.get("guided_blueprints", [])))

    for label, bps in (
        ("出题蓝图", exercise_blueprints),
        ("复习蓝图", review_blueprints),
        ("引导蓝图", guided_blueprints),
    ):
        if len(bps) > MAX_BLUEPRINTS_PER_KIND:
            raise ValueError(
                f"目标工作区 {target_workspace_id} 合并后{label}数 ({len(bps)}) 超过上限 {MAX_BLUEPRINTS_PER_KIND}"
            )

    blueprints_copied = (
        len(remapped_blueprints["exercise_blueprints"])
        + len(remapped_blueprints["review_blueprints"])
        + len(remapped_blueprints["guided_blueprints"])
        if include_blueprints
        else 0
    )

    next_catalog = {
        "workspace_id": target_workspace_id,
        "topics": next_topics,
        "exercise_blueprints": exercise_blueprints,
        "review_blueprints": review_blueprints,
        "guided_blueprints": guided_blueprints,
    }
    return WorkspaceDistributionPlan(
        source_workspace_id=source_workspace_id,
        target_workspace_id=target_workspace_id,
        mode=mode,
        next_catalog=next_catalog,
        page_writes=page_writes,
        asset_writes=list(asset_writes_by_path.values()),
        file_writes=list(file_writes_by_id.values()),
        summary={
            "topics_created": topics_created,
            "topics_updated": topics_updated,
            "points_created": points_created,
            "points_updated": points_updated,
            "pages_written": len(page_writes),
            "pages_published": sum(1 for page in page_writes if page["publish"]),
            "assets_copied": len(asset_writes_by_path),
            "files_copied": len(file_writes_by_id),
            "blueprints_copied": blueprints_copied,
        },
    )
