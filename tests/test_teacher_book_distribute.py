"""Tests for cross-classroom textbook distribution from an admin workspace."""

from __future__ import annotations

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient

from core.identity import AccessDeniedError, AuthenticatedPrincipal
from core.rbac import Permission
from gateway.book_distribution import derived_book_id
from gateway.core import BackendGateway
from gateway.repository import GatewayRepository
from server.teacher.models import DistributeTeacherBookRequest, TeacherCatalog
from server.teacher.service import teacher_service
from server.web.app import create_app
from server.web.auth import SameOriginSessionAuth
from test_web_api import FakeEngine, FakeSessions


SECRET = "test-secret-that-is-long-enough-for-hmac"
FILE_UUID_1 = "550e8400-e29b-41d4-a716-446655440000"


def _setup_source_and_classroom(tmp_path):
    repo = GatewayRepository(tmp_path / "gateway.sqlite3")
    gateway = BackendGateway(
        engine=FakeEngine(),
        repository=repo,
        sessions=FakeSessions(),
    )

    src_ws = "admin-ws"
    dst_ws = "classroom-ws-1"
    dst_ws_2 = "classroom-ws-2"

    # Admin source catalog with topics, images, embedded files, and blueprints.
    source_catalog = {
        "workspace_id": src_ws,
        "topics": [
            {
                "id": "demo-python-pytorch",
                "name": "Python 与 PyTorch 基础",
                "description": "基础专题",
                "status": "enabled",
                "knowledge_points": [
                    {
                        "id": "demo-tensor",
                        "name": "张量与形状",
                        "markdown": "# 张量",
                        "status": "enabled",
                        "sort_order": 0,
                        "question_types": ["简答", "编程题"],
                    },
                    {
                        "id": "demo-draft-only",
                        "name": "未发布草稿点",
                        "markdown": "# 草稿",
                        "status": "enabled",
                        "sort_order": 1,
                        "question_types": ["简答"],
                    },
                ],
            },
            {
                "id": "demo-transformer",
                "name": "Transformer 核心组件",
                "description": "注意力专题",
                "status": "enabled",
                "knowledge_points": [
                    {
                        "id": "demo-attention",
                        "name": "注意力机制",
                        "markdown": "# 注意力",
                        "status": "enabled",
                        "sort_order": 0,
                        "question_types": ["简答"],
                    }
                ],
            },
        ],
        "exercise_blueprints": [
            {
                "id": "ex-bp-1",
                "name": "张量练习蓝图",
                "topic_id": "demo-python-pytorch",
                "knowledge_point_id": "demo-tensor",
                "instructions": "考察 Tensor 维度",
                "question_type": "编程题",
                "status": "enabled",
                "rubric": [{"criterion": "维度正确", "weight": 100}],
            }
        ],
        "review_blueprints": [
            {
                "id": "rv-bp-1",
                "name": "张量复习蓝图",
                "topic_id": "demo-python-pytorch",
                "knowledge_point_id": "demo-tensor",
                "instructions": "复盘 reshape",
                "exercise_blueprint_id": "ex-bp-1",
                "question_type": "简答",
                "status": "enabled",
                "rubric": [{"criterion": "解释清晰", "weight": 100}],
            }
        ],
        "guided_blueprints": [
            {
                "id": "gd-bp-1",
                "name": "张量引导蓝图",
                "topic_id": "demo-python-pytorch",
                "knowledge_point_id": "demo-tensor",
                "guidance": "从 shape 入手追问",
                "status": "enabled",
            }
        ],
    }
    repo.update_teaching_catalog(src_ws, source_catalog)

    repo.apply_knowledge_book_import(
        src_ws,
        [],
        [
            {
                "asset_path": "assets/pages/demo-evaluate/flow.png",
                "media_type": "image/png",
                "content": b"\x89PNG\r\n\x1a\nworkflow",
                "sha256": "fake-sha256-workflow",
            }
        ],
    )
    # Mark asset as published too, matching real publish flow.
    with repo._lock, repo._conn:
        repo._conn.execute(
            "UPDATE gateway_knowledge_book_assets SET published_content=draft_content WHERE workspace_id=?",
            (src_ws,),
        )

    repo.create_knowledge_book_file(
        workspace_id=src_ws,
        knowledge_point_id="demo-tensor",
        original_name="tensor_demo.py",
        display_name="张量示例.py",
        media_type="text/x-python",
        content=b"import torch\nprint(torch.zeros(2, 3).shape)\n",
        created_by="admin-1",
        file_id=FILE_UUID_1,
    )
    repo.update_knowledge_page(
        src_ws,
        "demo-tensor",
        f"# 张量与形状\n\n![流程图](/api/v1/learning/book/{src_ws}/assets/assets/pages/demo-evaluate/flow.png)\n\n"
        f"[张量示例.py](book-file:{FILE_UUID_1})",
    )
    repo.set_knowledge_book_file_refs(src_ws, "demo-tensor", "draft", [FILE_UUID_1])
    repo.publish_knowledge_page(
        src_ws, "demo-tensor", expected_revision=1, published_file_ids=[FILE_UUID_1]
    )

    repo.update_knowledge_page(src_ws, "demo-draft-only", "# 仅草稿内容")

    repo.update_knowledge_page(src_ws, "demo-attention", "# 注意力机制发布版")
    repo.publish_knowledge_page(src_ws, "demo-attention", expected_revision=1)

    # Target classroom 1 already has a teacher-created topic `实体抽取` -> `未命名知识点`.
    teacher_point_id = "9f38c377-27c3-4db4-8df4-958cbea0dbbc"
    repo.update_teaching_catalog(
        dst_ws,
        {
            "workspace_id": dst_ws,
            "topics": [
                {
                    "id": "teacher-topic-1",
                    "name": "实体抽取",
                    "description": "",
                    "status": "enabled",
                    "knowledge_points": [
                        {
                            "id": teacher_point_id,
                            "name": "未命名知识点",
                            "markdown": "",
                            "status": "enabled",
                            "sort_order": 0,
                            "question_types": ["简答"],
                        }
                    ],
                }
            ],
            "exercise_blueprints": [
                {
                    "id": "teacher-ex-bp",
                    "name": "实体抽取练习",
                    "topic_id": "teacher-topic-1",
                    "knowledge_point_id": teacher_point_id,
                    "instructions": "抽取人名",
                    "question_type": "简答",
                    "status": "draft",
                    "rubric": [],
                }
            ],
            "review_blueprints": [],
            "guided_blueprints": [],
        },
    )
    repo.update_knowledge_page(dst_ws, teacher_point_id, "# 实体抽取正文")
    repo.publish_knowledge_page(dst_ws, teacher_point_id, expected_revision=1)

    classrooms = [
        {
            "classroom_id": "class-1",
            "classroom_name": "NLP 24级1班",
            "workspace_id": dst_ws,
            "workspace_name": "1班工作区",
            "teacher_names": ["张老师"],
        },
        {
            "classroom_id": "class-2",
            "classroom_name": "NLP 24级2班",
            "workspace_id": dst_ws,
            "workspace_name": "1班工作区",
            "teacher_names": ["张老师"],
        },
        {
            "classroom_id": "class-3",
            "classroom_name": "NLP 24级3班",
            "workspace_id": dst_ws_2,
            "workspace_name": "3班工作区",
            "teacher_names": ["李老师"],
        },
        {
            "classroom_id": "class-admin",
            "classroom_name": "管理员示例班",
            "workspace_id": src_ws,
            "workspace_name": "管理员工作区",
            "teacher_names": ["管理员"],
        },
    ]

    admin_principal = AuthenticatedPrincipal(
        user_id="admin-1",
        workspace_ids=frozenset({src_ws}),
        roles=frozenset({"developer"}),
    )
    student_class1 = AuthenticatedPrincipal(
        user_id="student-1",
        workspace_ids=frozenset({dst_ws}),
        classroom_ids=frozenset({"class-1"}),
        roles=frozenset({"student"}),
        permissions=frozenset({
            Permission.LEARNING_CONTENT_READ_PUBLIC,
            Permission.LEARNING_CONTENT_READ_WORKSPACE,
        }),
    )
    return repo, gateway, classrooms, admin_principal, student_class1, src_ws, dst_ws, dst_ws_2


@pytest.mark.asyncio
async def test_distribute_merge_preserves_teacher_topics_rewrites_assets_and_is_idempotent(tmp_path):
    repo, gateway, classrooms, admin_principal, student_class1, src_ws, dst_ws, dst_ws_2 = (
        _setup_source_and_classroom(tmp_path)
    )

    targets_info = await teacher_service.distribute_book_targets(
        admin_principal, gateway, src_ws, classrooms_fallback=classrooms
    )
    assert targets_info["source_workspace_id"] == src_ws
    assert [t["id"] for t in targets_info["topics"]] == ["demo-python-pytorch", "demo-transformer"]
    assert targets_info["topics"][0]["total_points"] == 2
    assert targets_info["topics"][0]["published_points"] == 1
    assert targets_info["blueprint_counts"] == {"exercise": 1, "review": 1, "guided": 1}
    same_ws_flags = {c["classroom_id"]: c["is_same_workspace"] for c in targets_info["classrooms"]}
    assert same_ws_flags["class-admin"] is True
    assert same_ws_flags["class-1"] is False

    # Distribute defaults: merge, published only, publish_immediately=True, include_blueprints=False
    # Selecting both class-1 and class-2 (which share dst_ws) deduplicates target workspace writes!
    resp = await teacher_service.distribute_teacher_book(
        admin_principal,
        gateway,
        src_ws,
        DistributeTeacherBookRequest(classroom_ids=["class-1", "class-2", "class-3"]),
        classrooms_fallback=classrooms,
    )
    assert len(resp["targets"]) == 2
    first_target = next(item for item in resp["targets"] if item["workspace_id"] == dst_ws)
    assert first_target["classroom_names"] == ["NLP 24级1班", "NLP 24级2班"]
    assert first_target["topics_created"] == 2
    assert first_target["topics_updated"] == 0
    assert first_target["points_created"] == 2  # published only skips demo-draft-only!
    assert first_target["pages_written"] == 2
    assert first_target["pages_published"] == 2
    assert first_target["assets_copied"] == 1
    assert first_target["files_copied"] == 1
    assert first_target["blueprints_copied"] == 0

    # Target catalog passes strict schema validation and retains teacher's existing topic & blueprint!
    merged_catalog = TeacherCatalog.model_validate(repo.get_teaching_catalog(dst_ws)["catalog"])
    topic_names = [topic.name for topic in merged_catalog.topics]
    assert topic_names == ["实体抽取", "Python 与 PyTorch 基础", "Transformer 核心组件"]
    assert [bp.id for bp in merged_catalog.exercise_blueprints] == ["teacher-ex-bp"]

    # Classroom student now sees BOTH teacher's point AND admin's newly distributed published points!
    nav = await teacher_service.learning_book_navigation(student_class1, gateway, dst_ws)
    nav_titles = [item["title"] for item in nav["items"]]
    assert nav_titles == ["未命名知识点", "张量与形状", "注意力机制"]

    distributed_tensor_id = derived_book_id("point", src_ws, dst_ws, "demo-tensor")
    distributed_class3_tensor_id = derived_book_id("point", src_ws, dst_ws_2, "demo-tensor")
    assert distributed_tensor_id != distributed_class3_tensor_id

    page_res = await teacher_service.learning_book_page(
        student_class1, gateway, dst_ws, distributed_tensor_id
    )
    page = page_res["page"]
    assert f"/api/v1/learning/book/{dst_ws}/assets/" in page["content_markdown"]
    assert f"/api/v1/learning/book/{src_ws}/assets/" not in page["content_markdown"]
    assert len(page["files"]) == 1
    cloned_file_id = page["files"][0]["id"]
    assert cloned_file_id != FILE_UUID_1
    assert f"book-file:{cloned_file_id}" in page["content_markdown"]

    # Student can actually fetch both the copied image asset and the cloned attachment file!
    asset_url_path = page["content_markdown"].split(f"/api/v1/learning/book/{dst_ws}/assets/")[1].split(")")[0]
    asset = await teacher_service.knowledge_book_asset(student_class1, gateway, dst_ws, asset_url_path)
    assert asset["content"] == b"\x89PNG\r\n\x1a\nworkflow"
    downloaded = await teacher_service.learning_book_file(
        student_class1, gateway, dst_ws, cloned_file_id
    )
    assert downloaded["content"] == b"import torch\nprint(torch.zeros(2, 3).shape)\n"

    # Second distribution in merge mode updates in-place (idempotent, no duplicates!)
    repo.update_knowledge_page(src_ws, "demo-attention", "# 注意力机制第二版")
    repo.publish_knowledge_page(src_ws, "demo-attention", expected_revision=2)

    second_resp = await teacher_service.distribute_teacher_book(
        admin_principal,
        gateway,
        src_ws,
        DistributeTeacherBookRequest(
            classroom_ids=["class-1"],
            include_blueprints=True,
        ),
        classrooms_fallback=classrooms,
    )
    second_target = second_resp["targets"][0]
    assert second_target["topics_created"] == 0
    assert second_target["topics_updated"] == 2
    assert second_target["points_created"] == 0
    assert second_target["points_updated"] == 2
    assert second_target["blueprints_copied"] == 3

    updated_catalog = TeacherCatalog.model_validate(repo.get_teaching_catalog(dst_ws)["catalog"])
    assert [t.name for t in updated_catalog.topics] == [
        "实体抽取",
        "Python 与 PyTorch 基础",
        "Transformer 核心组件",
    ]
    assert len(updated_catalog.exercise_blueprints) == 2
    assert len(updated_catalog.review_blueprints) == 1
    assert len(updated_catalog.guided_blueprints) == 1
    assert updated_catalog.review_blueprints[0].exercise_blueprint_id == derived_book_id(
        "blueprint", src_ws, dst_ws, "ex-bp-1"
    )

    distributed_attn_id = derived_book_id("point", src_ws, dst_ws, "demo-attention")
    attn_page = (
        await teacher_service.learning_book_page(student_class1, gateway, dst_ws, distributed_attn_id)
    )["page"]
    assert "注意力机制第二版" in attn_page["content_markdown"]


@pytest.mark.asyncio
async def test_distribute_replace_mode_and_draft_option_and_permissions(tmp_path):
    repo, gateway, classrooms, admin_principal, student_class1, src_ws, dst_ws, _ = (
        _setup_source_and_classroom(tmp_path)
    )

    # Ordinary teacher cannot view targets or distribute across classrooms.
    normal_teacher = AuthenticatedPrincipal(
        user_id="teacher-1",
        workspace_ids=frozenset({src_ws}),
        roles=frozenset({"teacher"}),
        permissions=frozenset({Permission.LEARNING_CONTENT_MANAGE}),
    )
    with pytest.raises(AccessDeniedError):
        await teacher_service.distribute_book_targets(
            normal_teacher, gateway, src_ws, classrooms_fallback=classrooms
        )
    with pytest.raises(AccessDeniedError):
        await teacher_service.distribute_teacher_book(
            normal_teacher,
            gateway,
            src_ws,
            DistributeTeacherBookRequest(classroom_ids=["class-1"]),
            classrooms_fallback=classrooms,
        )

    # Cannot target a classroom bound to the source workspace itself.
    with pytest.raises(ValueError, match="同一工作区"):
        await teacher_service.distribute_teacher_book(
            admin_principal,
            gateway,
            src_ws,
            DistributeTeacherBookRequest(classroom_ids=["class-admin"]),
            classrooms_fallback=classrooms,
        )

    # Replace mode with draft included & publish_immediately=False overwrites target cleanly.
    replace_resp = await teacher_service.distribute_teacher_book(
        admin_principal,
        gateway,
        src_ws,
        DistributeTeacherBookRequest(
            classroom_ids=["class-1"],
            topic_ids=["demo-python-pytorch"],
            mode="replace",
            source_scope="draft",
            publish_immediately=False,
            include_blueprints=False,
        ),
        classrooms_fallback=classrooms,
    )
    target = replace_resp["targets"][0]
    assert target["topics_created"] == 1
    assert target["points_created"] == 2  # includes demo-draft-only
    assert target["pages_written"] == 2
    assert target["pages_published"] == 0
    assert target["blueprints_copied"] == 0

    replaced_catalog = TeacherCatalog.model_validate(repo.get_teaching_catalog(dst_ws)["catalog"])
    assert [t.name for t in replaced_catalog.topics] == ["Python 与 PyTorch 基础"]
    assert replaced_catalog.exercise_blueprints == []
    assert repo.list_knowledge_pages(dst_ws) != []
    assert all(page["published_markdown"] is None for page in repo.list_knowledge_pages(dst_ws))


def test_distribute_http_routes_enforce_admin_and_audit(tmp_path, monkeypatch):
    import server.web.app as web_app_module

    repo, _gateway, _classrooms, _admin, _student, src_ws, dst_ws, _ = _setup_source_and_classroom(
        tmp_path
    )

    class _ScalarList:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return self._rows

    class _FakeSession:
        def add(self, _obj):
            return None

        async def scalars(self, _stmt):
            return _ScalarList([])

        @asynccontextmanager
        async def begin(self):
            yield

    class _FakeSessionFactory:
        @asynccontextmanager
        async def __call__(self):
            yield _FakeSession()

        begin = __call__

    factory = _FakeSessionFactory()
    monkeypatch.setattr(
        BackendGateway,
        "authorization_session_factory",
        property(lambda self: factory),
    )
    for name in ("reconcile_all_storage_accounts", "purge_expired_storage_trash", "purge_expired_guest_data"):
        monkeypatch.setattr(f"gateway.core.{name}", AsyncMock(return_value=0))

    active_role = {"role": "developer"}

    async def fake_for_username(_session, username):
        return AuthenticatedPrincipal(
            user_id=username,
            workspace_ids=frozenset({src_ws, dst_ws}),
            roles=frozenset({active_role["role"]}),
            permissions=frozenset({
                Permission.LEARNING_CONTENT_READ_PUBLIC,
                Permission.LEARNING_CONTENT_READ_WORKSPACE,
                Permission.LEARNING_CONTENT_MANAGE,
                Permission.LEARNING_PROGRESS_READ_CLASSROOM,
            }),
        )

    async def fake_for_user_id(_session, user_id):
        return AuthenticatedPrincipal(
            user_id=user_id,
            workspace_ids=frozenset({src_ws, dst_ws}),
            roles=frozenset({active_role["role"]}),
            permissions=frozenset({
                Permission.LEARNING_CONTENT_READ_PUBLIC,
                Permission.LEARNING_CONTENT_READ_WORKSPACE,
                Permission.LEARNING_CONTENT_MANAGE,
                Permission.LEARNING_PROGRESS_READ_CLASSROOM,
            }),
        )

    monkeypatch.setattr(web_app_module.rbac_service, "principal_for_username", fake_for_username)
    monkeypatch.setattr(web_app_module.rbac_service, "principal_for_user_id", fake_for_user_id)

    repo.list_classroom_book_targets = lambda: [  # type: ignore[method-assign]
        {
            "classroom_id": "class-1",
            "classroom_name": "NLP 24级1班",
            "workspace_id": dst_ws,
            "workspace_name": "1班工作区",
            "teacher_names": ["张老师"],
            "topic_count": 1,
            "published_page_count": 1,
        }
    ]

    gateway = BackendGateway(
        engine=FakeEngine(),
        repository=repo,
        sessions=FakeSessions(),
    )
    auth = SameOriginSessionAuth(
        secret=SECRET,
        allowed_origins=["http://testserver"],
        username="nova",
        password_hash=PasswordHasher().hash("test-password"),
        roles=frozenset({"developer"}),
    )
    app = create_app(gateway_factory=lambda: gateway, auth=auth, allowed_hosts=["testserver"])

    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "nova", "password": "test-password"},
            headers={"Origin": "http://testserver"},
        )
        assert login.status_code == 200
        csrf = login.json()["csrf_token"]
        headers = {"Origin": "http://testserver", "X-CSRF-Token": csrf}

        targets_resp = client.get(f"/api/v1/teacher/book/{src_ws}/distribute/targets")
        assert targets_resp.status_code == 200, targets_resp.text
        assert targets_resp.json()["classrooms"][0]["classroom_id"] == "class-1"

        distribute_resp = client.post(
            f"/api/v1/teacher/book/{src_ws}/distribute",
            json={"classroom_ids": ["class-1"]},
            headers=headers,
        )
        assert distribute_resp.status_code == 200
        assert distribute_resp.json()["mode"] == "merge"
        assert distribute_resp.json()["include_blueprints"] is False
        assert distribute_resp.json()["targets"][0]["topics_created"] == 2

        invalid_resp = client.post(
            f"/api/v1/teacher/book/{src_ws}/distribute",
            json={"classroom_ids": ["unknown-class"]},
            headers=headers,
        )
        assert invalid_resp.status_code == 422
        assert invalid_resp.json()["code"] == "invalid_book_distribution"

        # Switch principal role to normal teacher -> blocked with 403!
        active_role["role"] = "teacher"
        forbidden_targets = client.get(f"/api/v1/teacher/book/{src_ws}/distribute/targets")
        assert forbidden_targets.status_code == 403
        forbidden_post = client.post(
            f"/api/v1/teacher/book/{src_ws}/distribute",
            json={"classroom_ids": ["class-1"]},
            headers=headers,
        )
        assert forbidden_post.status_code == 403


def test_mysql_repository_list_classroom_book_targets_sql():
    from sqlalchemy import create_engine, text as sa_text
    from sqlalchemy.pool import StaticPool
    from gateway.mysql_repository import MySQLGatewayRepository

    engine = create_engine(
        "sqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    tables = [
        "nlp_workspaces(id TEXT, slug TEXT, name TEXT, status TEXT)",
        "nlp_classrooms(id TEXT, workspace_id TEXT, name TEXT, status TEXT)",
        "nlp_users(id TEXT, username TEXT, display_name TEXT, status TEXT, deleted_at TEXT)",
        "nlp_classroom_members(classroom_id TEXT, user_id TEXT, member_role TEXT, status TEXT)",
        "nlp_course_topics(id TEXT, workspace_id TEXT, name TEXT)",
        "nlp_knowledge_pages(id TEXT, workspace_id TEXT, knowledge_point_id TEXT, published_markdown TEXT)",
    ]
    with engine.begin() as c:
        for table in tables:
            c.execute(sa_text("CREATE TABLE " + table))
        c.execute(
            sa_text(
                "INSERT INTO nlp_workspaces VALUES "
                "('ws-1','w1','一班空间','active'),('ws-2','w2','二班空间','active')"
            )
        )
        c.execute(
            sa_text(
                "INSERT INTO nlp_classrooms VALUES "
                "('c-1','ws-1','NLP 1班','active'),"
                "('c-2','ws-1','NLP 2班','active'),"
                "('c-3','ws-2','NLP 3班','active'),"
                "('c-old','ws-2','停用班','inactive')"
            )
        )
        c.execute(
            sa_text(
                "INSERT INTO nlp_users VALUES "
                "('u-t1','zhang','张老师','active',NULL),"
                "('u-s1','stu','学生A','active',NULL)"
            )
        )
        c.execute(
            sa_text(
                "INSERT INTO nlp_classroom_members VALUES "
                "('c-1','u-t1','teacher','active'),"
                "('c-1','u-s1','student','active')"
            )
        )
        c.execute(sa_text("INSERT INTO nlp_course_topics VALUES ('t-1','ws-1','实体抽取')"))
        c.execute(
            sa_text(
                "INSERT INTO nlp_knowledge_pages VALUES "
                "('pg-1','ws-1','kp-1','已发布'),('pg-2','ws-1','kp-2',NULL)"
            )
        )

    repo = object.__new__(MySQLGatewayRepository)
    repo._engine = engine
    targets = repo.list_classroom_book_targets()
    assert [t["classroom_id"] for t in targets] == ["c-1", "c-2", "c-3"]
    assert targets[0]["teacher_names"] == ["张老师"]
    assert targets[0]["topic_count"] == 1
    assert targets[0]["published_page_count"] == 1
    assert targets[1]["workspace_id"] == "ws-1"
    assert targets[2]["topic_count"] == 0
    assert targets[2]["published_page_count"] == 0
