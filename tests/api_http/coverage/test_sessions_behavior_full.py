"""Durable AgentSession behavior at the real HTTP boundary."""

from __future__ import annotations

import pytest

from ..support.chat import submit_turn, wait_for_turn
from ..support.http import json_response, problem_response
from ..support.resources import create_session, create_user


pytestmark = pytest.mark.api_full


def test_session_storage_through_chat_and_deletion(authenticated_client_for, developer_user, mysql_probe):
    student = create_user(authenticated_client_for(developer_user), role="student")
    client = authenticated_client_for(student)
    workspace = mysql_probe.scalar(
        "SELECT workspace_id FROM nlp_workspace_members WHERE user_id=:owner LIMIT 1", owner=student.user_id,
    )

    def used():
        return int(mysql_probe.scalar(
            "SELECT core_used_bytes FROM nlp_storage_accounts WHERE owner_user_id=:owner",
            owner=student.user_id,
        ) or 0)

    sid = create_session(client, workspace_id=workspace)["session_id"]
    empty = len(sid.encode("utf-8"))
    assert used() == empty
    path = f"/api/v1/sessions/{sid}"

    def send(content):
        turn = submit_turn(client, session_id=sid, content=content)
        assert wait_for_turn(client, turn["turn_id"])["status"] == "completed"

    send("你好")
    without_title = mysql_probe.scalar(
        "SELECT a.core_used_bytes - OCTET_LENGTH(c.title) FROM nlp_storage_accounts a "
        "JOIN nlp_conversations c ON c.owner_user_id=a.owner_user_id WHERE c.id=:sid",
        sid=sid,
    )
    title = "中文🌍"
    json_response(client.patch(path, json={"title": title}), 200)
    assert used() == without_title + len(title.encode("utf-8"))
    first_turn_usage = used()
    send("再见")
    assert used() > first_turn_usage
    assert client.delete(path).status_code == 204
    # The soft-deleted conversation retains its id and manual title.
    assert used() == empty + len(title.encode("utf-8"))


def test_session_read_rename_listing_and_empty_subresources(
    authenticated_client,
    student_user,
) -> None:
    created = create_session(
        authenticated_client,
        workspace_id=student_user.workspace_id,
    )
    session_id = created["session_id"]
    assert created["workspace_id"] == student_user.workspace_id

    resolved = json_response(
        authenticated_client.get(f"/api/v1/sessions/{session_id}"),
        200,
    )
    assert resolved["session_id"] == session_id
    assert resolved["user_id"] == student_user.user_id

    renamed = json_response(
        authenticated_client.patch(
            f"/api/v1/sessions/{session_id}",
            json={"title": "Full behavior session"},
        ),
        200,
    )
    assert renamed == {"session_id": session_id, "title": "Full behavior session"}

    listed = json_response(
        authenticated_client.get("/api/v1/sessions?limit=10&offset=0"),
        200,
    )
    assert any(
        item["session_id"] == session_id
        and item["title"] == "Full behavior session"
        for item in listed["items"]
    )

    messages = json_response(
        authenticated_client.get(f"/api/v1/sessions/{session_id}/messages"),
        200,
    )
    turns = json_response(
        authenticated_client.get(f"/api/v1/sessions/{session_id}/turns?limit=10"),
        200,
    )
    assert messages == {"items": []}
    assert turns == {"items": []}

    invalid = authenticated_client.patch(
        f"/api/v1/sessions/{session_id}",
        json={"title": ""},
    )
    assert invalid.status_code == 422

    deleted = authenticated_client.delete(f"/api/v1/sessions/{session_id}")
    assert deleted.status_code == 204
    problem_response(
        authenticated_client.get(f"/api/v1/sessions/{session_id}"),
        404,
    )
