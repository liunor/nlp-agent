"""Minimal identity and session tables required by the MySQL foundation."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Computed,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    JSON,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.mysql import BIGINT, DATETIME, INTEGER, LONGBLOB, MEDIUMTEXT
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .base import Base, TimestampedModel
from .table_comments import TABLE_COMMENTS
from core.public_identity import generate_public_identity_id

# Quota tables share the same Alembic metadata.  Importing them here keeps
# metadata-based tooling (including foundation checks) aware of every active
# MySQL table without requiring callers to know the quota package layout.
from server.quota import models as _quota_models  # noqa: F401, E402


UUID = String(36, collation="ascii_bin")
SESSION_IDENTIFIER = String(128, collation="ascii_bin")


class UserModel(TimestampedModel, Base):
    __tablename__ = "nlp_users"
    __table_args__ = (
        # §4.3 / 阶段4：用户名大小写归一化唯一约束。``username_lower`` 是 STORED
        # 生成列（见下方定义），保证 "Alice" 与 "alice" 在数据库层视为重复，
        # 杜绝同户名大小写不同的重复账号。
        Index("uq_nlp_users_username_lower", "username_lower", unique=True),
        UniqueConstraint(
            "phone_number_normalized", name="uq_nlp_users_phone_number_normalized"
        ),
        Index("ix_nlp_users_phone_number", "phone_number"),
        Index("ix_nlp_users_phone_number_normalized", "phone_number_normalized"),
    )

    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    identity_id: Mapped[str] = mapped_column(String(16, collation="ascii_bin"), unique=True, nullable=False, index=True, default=generate_public_identity_id)
    username: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    # 大小写归一化的持久化副本，由数据库自动计算（GENERATED ALWAYS AS (LOWER(username)) STORED）
    username_lower: Mapped[str] = mapped_column(
        String(64), Computed("LOWER(username)", persisted=True), nullable=False
    )
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    display_name: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="active")
    authorization_version: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="1"
    )
    # P1-2 / 阶段5：软删生命周期。标记删除时间而非硬删除，保留学习历史与外键级联。
    deleted_at: Mapped[datetime | None] = mapped_column(
        DATETIME(fsp=6), nullable=True, index=True
    )
    last_login_at: Mapped[datetime | None] = mapped_column(
        DATETIME(fsp=6), nullable=True, index=True
    )
    # 邮箱注册：``email`` 为展示值，``email_normalized`` 为大小写归一化的持久化
    # 身份键（唯一），自助注册/登录均以邮箱为凭证。
    email: Mapped[str | None] = mapped_column(
        String(254), nullable=True, index=True
    )
    email_normalized: Mapped[str | None] = mapped_column(
        String(254), nullable=True, unique=True, index=True
    )
    phone_number: Mapped[str | None] = mapped_column(String(20), nullable=True)
    phone_number_normalized: Mapped[str | None] = mapped_column(String(16), nullable=True)
    registration_source: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default="manual"
    )

    sessions: Mapped[list["SessionModel"]] = relationship(back_populates="user")


class RoleModel(TimestampedModel, Base):
    __tablename__ = "nlp_roles"

    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    code: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    description: Mapped[str] = mapped_column(String(500), nullable=False, server_default="")
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="active")
    is_builtin: Mapped[bool] = mapped_column(nullable=False, server_default="1")


class PermissionModel(TimestampedModel, Base):
    __tablename__ = "nlp_permissions"
    __table_args__ = (
        UniqueConstraint("domain_name", "resource_name", "action_name", name="uq_nlp_permissions_triplet"),
    )

    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    code: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    domain_name: Mapped[str] = mapped_column(String(64), nullable=False)
    resource_name: Mapped[str] = mapped_column(String(64), nullable=False)
    action_name: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str] = mapped_column(String(500), nullable=False, server_default="")
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="active")
    is_builtin: Mapped[bool] = mapped_column(nullable=False, server_default="1")


class UserRoleModel(Base):
    __tablename__ = "nlp_user_roles"

    user_id: Mapped[str] = mapped_column(
        UUID, ForeignKey("nlp_users.id", ondelete="CASCADE"), primary_key=True
    )
    role_id: Mapped[str] = mapped_column(
        UUID, ForeignKey("nlp_roles.id", ondelete="RESTRICT"), primary_key=True
    )
    assigned_at: Mapped[datetime] = mapped_column(
        DATETIME(fsp=6), server_default=func.utc_timestamp(6), nullable=False
    )
    expires_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6), index=True)
    assigned_by_user_id: Mapped[str | None] = mapped_column(
        UUID, ForeignKey("nlp_users.id", ondelete="SET NULL")
    )


class FeedbackThreadModel(TimestampedModel, Base):
    __tablename__ = "nlp_feedback_threads"
    __table_args__ = (
        UniqueConstraint("user_id", name="uq_nlp_feedback_threads_user_id"),
        Index("ix_nlp_feedback_threads_updated_at", "updated_at"),
        Index("ix_nlp_feedback_threads_status", "status"),
        Index("ix_nlp_feedback_threads_category", "category"),
        CheckConstraint(
            "status IN ('open','under_review','planned','in_progress','complete','closed')",
            name="status",
        ),
        CheckConstraint(
            "category IN ('feature','ux','bug','other')",
            name="category",
        ),
        CheckConstraint(
            "priority IN ('low','medium','high')",
            name="priority",
        ),
    )

    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    user_id: Mapped[str] = mapped_column(UUID, ForeignKey("nlp_users.id", ondelete="CASCADE"), nullable=False)
    developer_read_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6), nullable=True)
    student_read_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="open")
    category: Mapped[str] = mapped_column(String(16), nullable=False, server_default="other")
    priority: Mapped[str] = mapped_column(String(16), nullable=False, server_default="medium")


class FeedbackMessageModel(TimestampedModel, Base):
    __tablename__ = "nlp_feedback_messages"
    __table_args__ = (
        Index("ix_nlp_feedback_messages_thread_created", "thread_id", "created_at"),
        CheckConstraint(
            "sender_type IN ('student', 'developer')",
            # Short name on purpose: the metadata naming convention expands it
            # to ck_nlp_feedback_messages_sender_type.
            name="sender_type",
        ),
    )

    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    thread_id: Mapped[str] = mapped_column(UUID, ForeignKey("nlp_feedback_threads.id", ondelete="CASCADE"), nullable=False)
    sender_user_id: Mapped[str] = mapped_column(UUID, ForeignKey("nlp_users.id", ondelete="CASCADE"), nullable=False)
    sender_type: Mapped[str] = mapped_column(String(16), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)


class RolePermissionModel(Base):
    __tablename__ = "nlp_role_permissions"

    role_id: Mapped[str] = mapped_column(
        UUID, ForeignKey("nlp_roles.id", ondelete="CASCADE"), primary_key=True
    )
    permission_id: Mapped[str] = mapped_column(
        UUID, ForeignKey("nlp_permissions.id", ondelete="RESTRICT"), primary_key=True
    )
    granted_at: Mapped[datetime] = mapped_column(
        DATETIME(fsp=6), server_default=func.utc_timestamp(6), nullable=False
    )
    granted_by_user_id: Mapped[str | None] = mapped_column(
        UUID, ForeignKey("nlp_users.id", ondelete="SET NULL")
    )


class RolePermissionScopeModel(Base):
    __tablename__ = "nlp_role_permission_scopes"

    role_id: Mapped[str] = mapped_column(
        UUID, ForeignKey("nlp_roles.id", ondelete="CASCADE"), primary_key=True
    )
    permission_id: Mapped[str] = mapped_column(
        UUID, ForeignKey("nlp_permissions.id", ondelete="RESTRICT"), primary_key=True
    )
    scope_type: Mapped[str] = mapped_column(String(32), primary_key=True)


class WorkspaceMemberModel(TimestampedModel, Base):
    __tablename__ = "nlp_workspace_members"
    __table_args__ = (Index("ix_nlp_workspace_members_user_status", "user_id", "status"),)

    workspace_id: Mapped[str] = mapped_column(
        UUID, ForeignKey("nlp_workspaces.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[str] = mapped_column(
        UUID, ForeignKey("nlp_users.id", ondelete="CASCADE"), primary_key=True
    )
    member_type: Mapped[str] = mapped_column(String(32), nullable=False, server_default="member")
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="active")


class AuthorizationAuditLogModel(Base):
    """Append-only authorization decisions and RBAC administration evidence."""

    __tablename__ = "nlp_authorization_audit_logs"
    __table_args__ = (
        Index("ix_nlp_authorization_audit_actor_created", "actor_user_id", "created_at"),
        Index("ix_nlp_authorization_audit_target_created", "target_user_id", "created_at"),
        Index("ix_nlp_authorization_audit_created_at", "created_at"),
    )

    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    actor_user_id: Mapped[str | None] = mapped_column(
        UUID, ForeignKey("nlp_users.id", ondelete="SET NULL"), index=True
    )
    target_user_id: Mapped[str | None] = mapped_column(
        UUID, ForeignKey("nlp_users.id", ondelete="SET NULL"), index=True
    )
    decision: Mapped[str] = mapped_column(String(16), nullable=False)
    reason_code: Mapped[str] = mapped_column(String(64), nullable=False)
    permission_code: Mapped[str | None] = mapped_column(String(128))
    resource_type: Mapped[str | None] = mapped_column(String(64))
    resource_id: Mapped[str | None] = mapped_column(String(128))
    detail_json: Mapped[dict] = mapped_column(JSON, nullable=False, server_default="('{}')")
    created_at: Mapped[datetime] = mapped_column(
        DATETIME(fsp=6), server_default=func.utc_timestamp(6), nullable=False
    )


class ClassroomModel(TimestampedModel, Base):
    __tablename__ = "nlp_classrooms"
    __table_args__ = (
        UniqueConstraint("join_code", name="uq_nlp_classrooms_join_code"),
    )

    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    workspace_id: Mapped[str] = mapped_column(
        UUID, ForeignKey("nlp_workspaces.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    join_code: Mapped[str] = mapped_column(String(12), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="active")


class ClassroomMemberModel(TimestampedModel, Base):
    __tablename__ = "nlp_classroom_members"
    __table_args__ = (
        # §4.3 / 阶段4：按 (班级, 状态, 角色) 列活跃成员 / 计数
        Index("ix_nlp_classroom_members_class_status_role", "classroom_id", "status", "member_role"),
    )

    classroom_id: Mapped[str] = mapped_column(
        UUID, ForeignKey("nlp_classrooms.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[str] = mapped_column(
        UUID, ForeignKey("nlp_users.id", ondelete="CASCADE"), primary_key=True
    )
    member_role: Mapped[str] = mapped_column(String(16), nullable=False, server_default="student")
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="active")
    user: Mapped["UserModel"] = relationship(lazy="selectin")

class MenuModel(TimestampedModel, Base):
    __tablename__ = "nlp_menus"

    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    parent_id: Mapped[str | None] = mapped_column(UUID, ForeignKey("nlp_menus.id", ondelete="CASCADE"))
    menu_type: Mapped[str] = mapped_column(String(16), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    route_path: Mapped[str | None] = mapped_column(String(255))
    component_key: Mapped[str | None] = mapped_column(String(128))
    permission_id: Mapped[str | None] = mapped_column(UUID, ForeignKey("nlp_permissions.id", ondelete="SET NULL"))
    client_scope: Mapped[str | None] = mapped_column(String(16))
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    visible: Mapped[bool] = mapped_column(nullable=False, server_default="1")
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="active")


class RoleMenuModel(Base):
    __tablename__ = "nlp_role_menus"
    role_id: Mapped[str] = mapped_column(UUID, ForeignKey("nlp_roles.id", ondelete="CASCADE"), primary_key=True)
    menu_id: Mapped[str] = mapped_column(UUID, ForeignKey("nlp_menus.id", ondelete="CASCADE"), primary_key=True)


class WorkspaceModel(TimestampedModel, Base):
    __tablename__ = "nlp_workspaces"

    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    slug: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="active")


class SessionModel(TimestampedModel, Base):
    __tablename__ = "nlp_sessions"
    __table_args__ = (
        UniqueConstraint("token_hash", name="uq_nlp_sessions_token_hash"),
        # §4.3 / 阶段4：撤销 / 清理查询（按用户列出有效 / 已撤销会话、按过期时间清扫）
        Index("ix_nlp_sessions_user_revoked_expires", "user_id", "revoked_at", "expires_at"),
    )

    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    user_id: Mapped[str] = mapped_column(UUID, ForeignKey("nlp_users.id", ondelete="CASCADE"), nullable=False, index=True)
    workspace_id: Mapped[str] = mapped_column(UUID, ForeignKey("nlp_workspaces.id", ondelete="RESTRICT"), nullable=False, index=True)
    token_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    csrf_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    issued_at: Mapped[datetime] = mapped_column(
        DATETIME(fsp=6), server_default=func.utc_timestamp(6), nullable=False
    )
    last_seen_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6), nullable=True)
    authorization_version: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="1"
    )
    expires_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), nullable=False, index=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6), nullable=True)

    user: Mapped[UserModel] = relationship(back_populates="sessions")


class WsTicketModel(Base):
    __tablename__ = "nlp_ws_tickets"
    __table_args__ = (
        UniqueConstraint("ticket_hash", name="uq_nlp_ws_tickets_ticket_hash"),
        Index("ix_nlp_ws_tickets_session_expires", "auth_session_id", "expires_at"),
    )

    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    auth_session_id: Mapped[str] = mapped_column(
        UUID, ForeignKey("nlp_sessions.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[str] = mapped_column(
        UUID, ForeignKey("nlp_users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    workspace_id: Mapped[str] = mapped_column(
        UUID, ForeignKey("nlp_workspaces.id", ondelete="RESTRICT"), nullable=False
    )
    ticket_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    origin: Mapped[str] = mapped_column(String(255), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), nullable=False, index=True)
    used_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6), nullable=True)


class TeachingGoalModel(TimestampedModel, Base):
    __tablename__ = "nlp_teaching_goals"

    workspace_id: Mapped[str] = mapped_column(UUID, ForeignKey("nlp_workspaces.id", ondelete="RESTRICT"), primary_key=True)
    goal_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    revision: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False, server_default="0")


class CourseCatalogModel(TimestampedModel, Base):
    __tablename__ = "nlp_course_catalogs"

    workspace_id: Mapped[str] = mapped_column(UUID, ForeignKey("nlp_workspaces.id", ondelete="RESTRICT"), primary_key=True)
    revision: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False, server_default="0")
    published_revision: Mapped[int | None] = mapped_column(BIGINT(unsigned=True))


class CourseTopicModel(TimestampedModel, Base):
    __tablename__ = "nlp_course_topics"
    __table_args__ = (UniqueConstraint("workspace_id", "id", name="uq_nlp_course_topics_workspace_id_id"),)

    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    workspace_id: Mapped[str] = mapped_column(UUID, ForeignKey("nlp_course_catalogs.workspace_id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="enabled")
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")


class KnowledgePointModel(TimestampedModel, Base):
    __tablename__ = "nlp_knowledge_points"
    __table_args__ = (UniqueConstraint("workspace_id", "id", name="uq_nlp_knowledge_points_workspace_id_id"),)

    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    workspace_id: Mapped[str] = mapped_column(UUID, ForeignKey("nlp_course_catalogs.workspace_id", ondelete="CASCADE"), nullable=False)
    topic_id: Mapped[str] = mapped_column(UUID, ForeignKey("nlp_course_topics.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    markdown: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="enabled")
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")


class KnowledgePageModel(TimestampedModel, Base):
    """Long-form teacher-authored book content, separate from prompt context."""

    __tablename__ = "nlp_knowledge_pages"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "knowledge_point_id",
            name="uq_nlp_knowledge_pages_workspace_point",
        ),
    )

    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    workspace_id: Mapped[str] = mapped_column(
        UUID, ForeignKey("nlp_course_catalogs.workspace_id", ondelete="CASCADE"), nullable=False
    )
    knowledge_point_id: Mapped[str] = mapped_column(UUID, nullable=False)
    # MySQL 8.4 rejects defaults on TEXT/MEDIUMTEXT columns; repositories
    # provide the empty draft explicitly when creating a page.
    draft_markdown: Mapped[str] = mapped_column(MEDIUMTEXT, nullable=False)
    published_markdown: Mapped[str | None] = mapped_column(MEDIUMTEXT)
    revision: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False, server_default="0")
    published_revision: Mapped[int | None] = mapped_column(BIGINT(unsigned=True))


class KnowledgeBookAssetModel(TimestampedModel, Base):
    """Validated local image assets referenced by published book pages."""

    __tablename__ = "nlp_knowledge_book_assets"

    workspace_id: Mapped[str] = mapped_column(
        UUID, ForeignKey("nlp_course_catalogs.workspace_id", ondelete="CASCADE"), primary_key=True
    )
    asset_path: Mapped[str] = mapped_column(String(512, collation="utf8mb4_bin"), primary_key=True)
    media_type: Mapped[str] = mapped_column(String(64), nullable=False)
    draft_content: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    published_content: Mapped[bytes | None] = mapped_column(LargeBinary)
    size_bytes: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False)
    sha256: Mapped[str] = mapped_column(String(64, collation="ascii_bin"), nullable=False)

class KnowledgeBookFileModel(TimestampedModel, Base):
    """Text/code files embedded in teacher-authored knowledge-book pages."""

    __tablename__ = "nlp_knowledge_book_files"
    __table_args__ = (
        Index(
            "ix_nlp_knowledge_book_files_point",
            "workspace_id",
            "knowledge_point_id",
            "created_at",
            "id",
        ),
    )

    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    workspace_id: Mapped[str] = mapped_column(
        UUID, ForeignKey("nlp_course_catalogs.workspace_id", ondelete="CASCADE"), nullable=False
    )
    knowledge_point_id: Mapped[str] = mapped_column(UUID, nullable=False)
    original_name: Mapped[str] = mapped_column(String(255), nullable=False)
    display_name: Mapped[str] = mapped_column(String(255), nullable=False)
    media_type: Mapped[str] = mapped_column(String(128), nullable=False)
    content: Mapped[bytes] = mapped_column(LONGBLOB, nullable=False)
    size_bytes: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False)
    sha256: Mapped[str] = mapped_column(String(64, collation="ascii_bin"), nullable=False)
    created_by: Mapped[str] = mapped_column(String(128, collation="ascii_bin"), nullable=False)


class KnowledgeBookFileRefModel(Base):
    """Ordered draft/published references from a page to its embedded files."""

    __tablename__ = "nlp_knowledge_book_file_refs"
    __table_args__ = (
        CheckConstraint("state IN ('draft', 'published')", name="ck_nlp_book_file_refs_state"),
        ForeignKeyConstraint(
            ["file_id"], ["nlp_knowledge_book_files.id"],
            ondelete="CASCADE", name="fk_nlp_book_file_refs_file",
        ),
        Index("ix_nlp_knowledge_book_file_refs_file", "workspace_id", "file_id", "state"),
    )

    workspace_id: Mapped[str] = mapped_column(UUID, primary_key=True)
    knowledge_point_id: Mapped[str] = mapped_column(UUID, primary_key=True)
    state: Mapped[str] = mapped_column(String(16), primary_key=True)
    file_id: Mapped[str] = mapped_column(UUID, primary_key=True)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DATETIME(fsp=6), nullable=False, server_default=func.utc_timestamp(6)
    )

class WhiteboardLibraryItemModel(TimestampedModel, Base):
    """Globally shared Excalidraw library entries created by teaching roles."""

    __tablename__ = "nlp_whiteboard_library_items"
    __table_args__ = (Index("ix_nlp_whiteboard_library_created", "created_at", "id"),)

    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    asset_code: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    item_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_by: Mapped[str] = mapped_column(UUID, nullable=False)


class TeachingBlueprintModel(TimestampedModel, Base):
    __tablename__ = "nlp_teaching_blueprints"
    __table_args__ = (Index("ix_nlp_blueprints_assignment", "workspace_id", "kind", "topic_id", "knowledge_point_id", "status"),)

    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    workspace_id: Mapped[str] = mapped_column(UUID, ForeignKey("nlp_course_catalogs.workspace_id", ondelete="CASCADE"), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    topic_id: Mapped[str] = mapped_column(UUID, nullable=False)
    knowledge_point_id: Mapped[str | None] = mapped_column(UUID)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="draft")
    payload_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    revision: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False, server_default="0")


class BlueprintRubricModel(Base):
    __tablename__ = "nlp_blueprint_rubrics"
    __table_args__ = (UniqueConstraint("blueprint_id", "sort_order", name="uq_nlp_blueprint_rubrics_blueprint_id_sort_order"),)

    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    blueprint_id: Mapped[str] = mapped_column(UUID, ForeignKey("nlp_teaching_blueprints.id", ondelete="CASCADE"), nullable=False)
    criterion: Mapped[str] = mapped_column(Text, nullable=False)
    weight: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False)


class CourseCatalogVersionModel(Base):
    __tablename__ = "nlp_course_catalog_versions"
    __table_args__ = (UniqueConstraint("workspace_id", "revision", name="uq_nlp_course_catalog_versions_workspace_id_revision"),)

    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    workspace_id: Mapped[str] = mapped_column(UUID, ForeignKey("nlp_course_catalogs.workspace_id", ondelete="CASCADE"), nullable=False)
    revision: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False)
    snapshot_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    change_summary: Mapped[str] = mapped_column(String(500), nullable=False, server_default="")
    created_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), server_default=func.utc_timestamp(6), nullable=False)


class ConversationModel(TimestampedModel, Base):
    __tablename__ = "nlp_conversations"
    __table_args__ = (
        Index(
            "ix_nlp_conversations_owner_status_activity",
            "owner_user_id",
            "status",
            "last_message_at",
            "created_at",
        ),
    )
    id: Mapped[str] = mapped_column(SESSION_IDENTIFIER, primary_key=True)
    workspace_id: Mapped[str] = mapped_column(UUID, ForeignKey("nlp_workspaces.id", ondelete="RESTRICT"), nullable=False, index=True)
    owner_user_id: Mapped[str] = mapped_column(UUID, ForeignKey("nlp_users.id", ondelete="RESTRICT"), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False, server_default="")
    channel: Mapped[str] = mapped_column(String(32), nullable=False, server_default="web")
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="active")
    last_message_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6))
    # Basis of the last LLM-generated title: the newest completed turn's
    # ``completed_at``.  NULL until the first summary is written.  The
    # conditional UPDATEs key on this both to reject out-of-order overwrites and
    # to decide whether a newer completed turn makes regeneration due.
    title_updated_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6))
    # True once the user manually renames the session; the summarizer never
    # overwrites a manual title.
    title_is_manual: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="0")
    # Short-lived lease taken by the background summarizer before it pays for an
    # LLM call; prevents two workers from generating the same title concurrently.
    # On LLM failure the lease is extended (exponential backoff) instead of
    # cleared, so a dead model service does not trigger a retry storm.
    summary_lease_expires_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6))
    # How many LLM calls have been attempted for the current title generation,
    # driving the exponential-backoff lease above; reset to 0 on a successful
    # write.  It bounds the retry *rate*, never the retry *count*: the backoff
    # tops out at ``MAX_BACKOFF_S``, so a session that cannot be titled costs at
    # most one utility call per hour and starts succeeding again by itself once
    # the model recovers.  Capping the count instead would disable titling for
    # that session permanently, which no longer makes sense now that every
    # completed turn re-arms generation.
    summary_attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")


class TurnModel(TimestampedModel, Base):
    __tablename__ = "nlp_turns"
    __table_args__ = (UniqueConstraint("user_id", "conversation_id", "idempotency_key", name="uq_nlp_turns_user_conversation_idempotency"),)
    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    conversation_id: Mapped[str] = mapped_column(SESSION_IDENTIFIER, ForeignKey("nlp_conversations.id", ondelete="CASCADE"), nullable=False, index=True)
    workspace_id: Mapped[str] = mapped_column(UUID, nullable=False, index=True)
    user_id: Mapped[str] = mapped_column(UUID, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="accepted")
    input_text: Mapped[str] = mapped_column(Text, nullable=False)
    result_text: Mapped[str | None] = mapped_column(Text)
    error_kind: Mapped[str | None] = mapped_column(String(128))
    error_message: Mapped[str | None] = mapped_column(String(1000))
    learning_state_json: Mapped[dict | None] = mapped_column(JSON)
    idempotency_key: Mapped[str | None] = mapped_column(String(128))
    quota_reservation_id: Mapped[str | None] = mapped_column(
        UUID, ForeignKey("nlp_model_quota_reservations.id", ondelete="SET NULL"), index=True
    )
    claim_generation: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False, server_default="0")
    claimed_by: Mapped[str | None] = mapped_column(String(128))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6))
    heartbeat_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6))
    started_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6))
    completed_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6))


class RuntimeCapacityModel(Base):
    __tablename__ = "nlp_runtime_capacity"
    scope_key: Mapped[str] = mapped_column(String(32, collation="ascii_bin"), primary_key=True)
    queued_count: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False, server_default="0")
    running_count: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False, server_default="0")
    queue_capacity: Mapped[int] = mapped_column(INTEGER(unsigned=True), nullable=False, server_default="200")
    per_user_active_limit: Mapped[int] = mapped_column(INTEGER(unsigned=True), nullable=False, server_default="3")
    last_reconciled_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6))
    updated_at: Mapped[datetime] = mapped_column(
        DATETIME(fsp=6), server_default=func.utc_timestamp(6), nullable=False
    )


class TurnUserCapacityModel(Base):
    __tablename__ = "nlp_turn_user_capacity"
    user_id: Mapped[str] = mapped_column(UUID, primary_key=True)
    active_count: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False, server_default="0")
    updated_at: Mapped[datetime] = mapped_column(
        DATETIME(fsp=6), server_default=func.utc_timestamp(6), nullable=False
    )


class ModelQuotaAccountModel(Base):
    __tablename__ = "nlp_model_quota_accounts"
    user_id: Mapped[str] = mapped_column(UUID, primary_key=True)
    quota_tokens: Mapped[int | None] = mapped_column(BIGINT(unsigned=True))
    token_limit: Mapped[int | None] = mapped_column(BIGINT(unsigned=True))
    window_started_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6))
    window_ends_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6))
    reserved_tokens: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False, server_default="0")
    consumed_tokens: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False, server_default="0")
    used_tokens: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False, server_default="0")
    unknown_usage_events: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False, server_default="0")
    created_at: Mapped[datetime] = mapped_column(
        DATETIME(fsp=6), server_default=func.utc_timestamp(6), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DATETIME(fsp=6), server_default=func.utc_timestamp(6), onupdate=func.utc_timestamp(6), nullable=False
    )


class ModelQuotaReservationModel(Base):
    __tablename__ = "nlp_model_quota_reservations"
    __table_args__ = (
        UniqueConstraint("turn_id", name="uq_nlp_model_quota_reservations_turn_id"),
        Index("ix_nlp_model_quota_reservations_user_status", "user_id", "status"),
        Index("ix_nlp_model_quota_reservations_status_turn", "status", "turn_id"),
    )
    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    user_id: Mapped[str] = mapped_column(
        UUID, ForeignKey("nlp_model_quota_accounts.user_id", ondelete="RESTRICT"), nullable=False
    )
    workspace_id: Mapped[str | None] = mapped_column(UUID)
    turn_id: Mapped[str] = mapped_column(UUID, nullable=False)
    model_profile: Mapped[str | None] = mapped_column(String(64))
    reserved_tokens: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False)
    used_tokens: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False, server_default="0")
    settled_tokens: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False, server_default="0")
    pending_invocations: Mapped[int] = mapped_column(INTEGER(unsigned=True), nullable=False, server_default="0")
    unknown_usage_events: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False, server_default="0")
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="reserved")
    created_at: Mapped[datetime] = mapped_column(
        DATETIME(fsp=6), server_default=func.utc_timestamp(6), nullable=False
    )
    expires_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6))
    finalized_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6))


class ModelUsageIntentModel(Base):
    __tablename__ = "nlp_model_usage_intents"
    __table_args__ = (Index("ix_nlp_model_usage_intents_reservation", "reservation_id", "status"),)
    operation_id: Mapped[str] = mapped_column(UUID, primary_key=True)
    reservation_id: Mapped[str | None] = mapped_column(
        UUID, ForeignKey("nlp_model_quota_reservations.id", ondelete="RESTRICT")
    )
    user_id: Mapped[str] = mapped_column(UUID, nullable=False)
    reserved_tokens: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False)
    invocation_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="pending", index=True)
    created_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), nullable=False, server_default=func.utc_timestamp(6))


class ModelUsageEventModel(Base):
    __tablename__ = "nlp_model_usage_events"
    __table_args__ = (
        Index("ix_nlp_model_usage_events_user_completed", "user_id", "completed_at"),
        Index("ix_nlp_model_usage_events_turn", "turn_id", "completed_at"),
    )
    operation_id: Mapped[str] = mapped_column(UUID, primary_key=True)
    request_id: Mapped[str] = mapped_column(String(128), nullable=False)
    reservation_id: Mapped[str | None] = mapped_column(
        UUID, ForeignKey("nlp_model_quota_reservations.id", ondelete="SET NULL")
    )
    user_id: Mapped[str] = mapped_column(UUID, nullable=False)
    workspace_id: Mapped[str | None] = mapped_column(UUID)
    conversation_id: Mapped[str | None] = mapped_column(SESSION_IDENTIFIER)
    turn_id: Mapped[str | None] = mapped_column(UUID)
    worker_id: Mapped[str | None] = mapped_column(String(128))
    parent_operation_id: Mapped[str | None] = mapped_column(UUID)
    purpose: Mapped[str] = mapped_column(String(16), nullable=False)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    provider_model: Mapped[str] = mapped_column(String(128), nullable=False)
    model_profile: Mapped[str | None] = mapped_column(String(64))
    preset: Mapped[str] = mapped_column(String(128), nullable=False)
    route: Mapped[str | None] = mapped_column(String(128))
    pricing_key: Mapped[str | None] = mapped_column(String(160))
    pricing_version: Mapped[str | None] = mapped_column(String(64))
    charge_units: Mapped[int | None] = mapped_column(BIGINT(unsigned=True))
    attempt: Mapped[int] = mapped_column(INTEGER(unsigned=True), nullable=False)
    fallback_index: Mapped[int] = mapped_column(INTEGER(unsigned=True), nullable=False)
    input_tokens: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False)
    cached_input_tokens: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False)
    cache_write_input_tokens: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False)
    output_tokens: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False)
    reasoning_output_tokens: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False)
    total_tokens: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False)
    usage_source: Mapped[str] = mapped_column(String(16), nullable=False)
    provider_response_id: Mapped[str | None] = mapped_column(String(256))
    outcome_status: Mapped[str] = mapped_column(String(16), nullable=False)
    finish_reason: Mapped[str | None] = mapped_column(String(128))
    error_kind: Mapped[str | None] = mapped_column(String(128))
    started_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), nullable=False)
    completed_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), nullable=False)
    payload_sha256: Mapped[str] = mapped_column(String(64, collation="ascii_bin"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DATETIME(fsp=6), server_default=func.utc_timestamp(6), nullable=False
    )


class ConversationMessageModel(Base):
    __tablename__ = "nlp_conversation_messages"
    __table_args__ = (UniqueConstraint("conversation_id", "sequence", name="uq_nlp_conversation_messages_conversation_id_sequence"),)
    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    conversation_id: Mapped[str] = mapped_column(SESSION_IDENTIFIER, ForeignKey("nlp_conversations.id", ondelete="CASCADE"), nullable=False)
    turn_id: Mapped[str | None] = mapped_column(UUID, ForeignKey("nlp_turns.id", ondelete="SET NULL"))
    sequence: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), server_default=func.utc_timestamp(6), nullable=False)


class TurnEventModel(Base):
    __tablename__ = "nlp_turn_events"
    __table_args__ = (UniqueConstraint("turn_id", "sequence", name="uq_nlp_turn_events_turn_id_sequence"),)
    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    turn_id: Mapped[str] = mapped_column(UUID, ForeignKey("nlp_turns.id", ondelete="CASCADE"), nullable=False, index=True)
    sequence: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False)
    claim_generation: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False, server_default="0")
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    payload_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), server_default=func.utc_timestamp(6), nullable=False)


class ExerciseSessionModel(TimestampedModel, Base):
    __tablename__ = "nlp_exercise_sessions"
    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    conversation_id: Mapped[str] = mapped_column(SESSION_IDENTIFIER, ForeignKey("nlp_conversations.id", ondelete="CASCADE"), nullable=False, index=True)
    workspace_id: Mapped[str] = mapped_column(UUID, nullable=False)
    user_id: Mapped[str] = mapped_column(UUID, nullable=False)
    topic_id: Mapped[str] = mapped_column(UUID, nullable=False)
    mode: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="active")
    blueprint_snapshot_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6))


class ExerciseQuestionModel(Base):
    __tablename__ = "nlp_exercise_questions"
    __table_args__ = (UniqueConstraint("exercise_session_id", "sequence", name="uq_nlp_exercise_questions_session_sequence"),)
    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    exercise_session_id: Mapped[str] = mapped_column(UUID, ForeignKey("nlp_exercise_sessions.id", ondelete="CASCADE"), nullable=False)
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    question: Mapped[str] = mapped_column(Text, nullable=False)
    rubric_json: Mapped[list] = mapped_column(JSON, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="active")
    created_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), server_default=func.utc_timestamp(6), nullable=False)


class ExerciseAttemptModel(Base):
    __tablename__ = "nlp_exercise_attempts"
    __table_args__ = (UniqueConstraint("exercise_question_id", "attempt_number", name="uq_nlp_exercise_attempts_question_attempt"),)
    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    exercise_question_id: Mapped[str] = mapped_column(UUID, ForeignKey("nlp_exercise_questions.id", ondelete="CASCADE"), nullable=False)
    answer: Mapped[str] = mapped_column(Text, nullable=False)
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False)
    rubric_matches_json: Mapped[list] = mapped_column(JSON, nullable=False)
    normalized_score: Mapped[int] = mapped_column(Integer, nullable=False)
    passed: Mapped[bool] = mapped_column(nullable=False)
    feedback: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), server_default=func.utc_timestamp(6), nullable=False)


class LearningEvidenceModel(Base):
    __tablename__ = "nlp_learning_evidence"
    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    exercise_session_id: Mapped[str] = mapped_column(UUID, ForeignKey("nlp_exercise_sessions.id", ondelete="CASCADE"), nullable=False)
    exercise_question_id: Mapped[str] = mapped_column(UUID, ForeignKey("nlp_exercise_questions.id", ondelete="CASCADE"), nullable=False)
    blueprint_snapshot_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    learner_answer: Mapped[str] = mapped_column(Text, nullable=False)
    normalized_score: Mapped[int] = mapped_column(Integer, nullable=False)
    passed: Mapped[bool] = mapped_column(nullable=False)
    completed_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), server_default=func.utc_timestamp(6), nullable=False)


class GuidedSessionModel(TimestampedModel, Base):
    __tablename__ = "nlp_guided_sessions"
    __table_args__ = (Index("ix_nlp_guided_sessions_active", "conversation_id", "topic_id", "status"),)
    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    conversation_id: Mapped[str] = mapped_column(SESSION_IDENTIFIER, ForeignKey("nlp_conversations.id", ondelete="CASCADE"), nullable=False)
    workspace_id: Mapped[str] = mapped_column(UUID, nullable=False)
    user_id: Mapped[str] = mapped_column(UUID, nullable=False)
    topic_id: Mapped[str] = mapped_column(UUID, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="active")
    objective: Mapped[str] = mapped_column(Text, nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    state_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    blueprint_snapshot_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6))


class UserPreferenceModel(TimestampedModel, Base):
    __tablename__ = "nlp_user_preferences"
    user_id: Mapped[str] = mapped_column(UUID, primary_key=True)
    preferences_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    revision: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False, server_default="0")


class OutboxMessageModel(TimestampedModel, Base):
    __tablename__ = "nlp_outbox_messages"
    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    topic: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    payload_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="pending", index=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    available_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), nullable=False, server_default=func.utc_timestamp(6))
    locked_by: Mapped[str | None] = mapped_column(String(128))
    locked_until: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6))
    redis_message_id: Mapped[str | None] = mapped_column(String(128))
    published_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6))


class TurnCancellationModel(Base):
    __tablename__ = "nlp_turn_cancellations"
    turn_id: Mapped[str] = mapped_column(UUID, ForeignKey("nlp_turns.id", ondelete="CASCADE"), primary_key=True)
    requested_by: Mapped[str] = mapped_column(UUID, nullable=False)
    reason: Mapped[str] = mapped_column(String(500), nullable=False, server_default="")
    requested_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), nullable=False, server_default=func.utc_timestamp(6))


class ToolCallModel(TimestampedModel, Base):
    __tablename__ = "nlp_tool_calls"
    __table_args__ = (UniqueConstraint("turn_id", "operation_id", name="uq_nlp_tool_calls_turn_id_operation_id"),)
    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    turn_id: Mapped[str] = mapped_column(UUID, ForeignKey("nlp_turns.id", ondelete="CASCADE"), nullable=False)
    operation_id: Mapped[str] = mapped_column(String(128), nullable=False)
    claim_generation: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False)
    tool_name: Mapped[str] = mapped_column(String(128), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="pending")
    request_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    result_json: Mapped[dict | None] = mapped_column(JSON)


class DeadLetterModel(Base):
    __tablename__ = "nlp_dead_letters"
    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    turn_id: Mapped[str | None] = mapped_column(UUID)
    outbox_id: Mapped[str | None] = mapped_column(UUID)
    reason: Mapped[str] = mapped_column(String(500), nullable=False)
    payload_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    first_failed_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), nullable=False, server_default=func.utc_timestamp(6))
    last_failed_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), nullable=False, server_default=func.utc_timestamp(6))


class GatewayCompatModel(TimestampedModel, Base):
    """Historical schema declaration needed when Alembic replays revision 05.

    Runtime code must not use this retired projection; revision 20260802_11
    drops the table after its normalized replacements have been created.
    """

    __tablename__ = "nlp_gateway_compat"
    __table_args__ = (
        UniqueConstraint(
            "namespace",
            "aggregate_id",
            name="uq_nlp_gateway_compat_namespace_aggregate",
        ),
    )
    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    namespace: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    aggregate_id: Mapped[str] = mapped_column(String(128), nullable=False)
    payload_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    revision: Mapped[int] = mapped_column(
        BIGINT(unsigned=True), nullable=False, server_default="0"
    )


class AgentCheckpointModel(TimestampedModel, Base):
    __tablename__ = "nlp_agent_checkpoints"
    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    session_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    workspace_id: Mapped[str | None] = mapped_column(
        UUID, ForeignKey("nlp_workspaces.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    owner_user_id: Mapped[str | None] = mapped_column(
        UUID, ForeignKey("nlp_users.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    checkpoint_ns: Mapped[str] = mapped_column(String(128), nullable=False)
    checkpoint_id: Mapped[str] = mapped_column(String(128), nullable=False)
    checkpoint_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    metadata_json: Mapped[dict] = mapped_column(JSON, nullable=False)


class LangGraphCheckpointModel(Base):
    """Opaque LangGraph checkpoint envelope; payloads are serde-owned binary values."""
    __tablename__ = "nlp_langgraph_checkpoints"
    __table_args__ = (UniqueConstraint("thread_id", "checkpoint_ns", "checkpoint_id", name="uq_nlp_langgraph_checkpoint"),)

    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    thread_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    workspace_id: Mapped[str | None] = mapped_column(
        UUID, ForeignKey("nlp_workspaces.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    owner_user_id: Mapped[str | None] = mapped_column(
        UUID, ForeignKey("nlp_users.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    checkpoint_ns: Mapped[str] = mapped_column(String(128), nullable=False, server_default="")
    checkpoint_id: Mapped[str] = mapped_column(String(128), nullable=False)
    parent_checkpoint_id: Mapped[str | None] = mapped_column(String(128))
    checkpoint_type: Mapped[str] = mapped_column(String(64), nullable=False)
    checkpoint_blob: Mapped[bytes] = mapped_column(LargeBinary(length=16_777_215), nullable=False)
    metadata_type: Mapped[str] = mapped_column(String(64), nullable=False)
    metadata_blob: Mapped[bytes] = mapped_column(LargeBinary(length=16_777_215), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), server_default=func.utc_timestamp(6), nullable=False)


class LangGraphCheckpointBlobModel(Base):
    __tablename__ = "nlp_langgraph_checkpoint_blobs"
    __table_args__ = (UniqueConstraint("thread_id", "checkpoint_ns", "channel", "version", name="uq_nlp_langgraph_checkpoint_blob"),)

    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    thread_id: Mapped[str] = mapped_column(String(128), nullable=False)
    workspace_id: Mapped[str | None] = mapped_column(
        UUID, ForeignKey("nlp_workspaces.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    owner_user_id: Mapped[str | None] = mapped_column(
        UUID, ForeignKey("nlp_users.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    checkpoint_ns: Mapped[str] = mapped_column(String(128), nullable=False, server_default="")
    channel: Mapped[str] = mapped_column(String(128), nullable=False)
    version: Mapped[str] = mapped_column(String(128), nullable=False)
    value_type: Mapped[str] = mapped_column(String(64), nullable=False)
    value_blob: Mapped[bytes] = mapped_column(LargeBinary(length=16_777_215), nullable=False)


class LangGraphCheckpointWriteModel(Base):
    __tablename__ = "nlp_langgraph_checkpoint_writes"
    __table_args__ = (UniqueConstraint("thread_id", "checkpoint_ns", "checkpoint_id", "task_id", "write_index", name="uq_nlp_langgraph_checkpoint_write"),)

    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    thread_id: Mapped[str] = mapped_column(String(128), nullable=False)
    workspace_id: Mapped[str | None] = mapped_column(UUID, nullable=True, index=True)
    owner_user_id: Mapped[str | None] = mapped_column(UUID, nullable=True, index=True)
    checkpoint_ns: Mapped[str] = mapped_column(String(128), nullable=False, server_default="")
    checkpoint_id: Mapped[str] = mapped_column(String(128), nullable=False)
    task_id: Mapped[str] = mapped_column(String(128), nullable=False)
    write_index: Mapped[int] = mapped_column(Integer, nullable=False)
    channel: Mapped[str] = mapped_column(String(128), nullable=False)
    value_type: Mapped[str] = mapped_column(String(64), nullable=False)
    value_blob: Mapped[bytes] = mapped_column(LargeBinary(length=16_777_215), nullable=False)
    task_path: Mapped[str] = mapped_column(String(512), nullable=False, server_default="")


class ConversationTranscriptModel(Base):
    __tablename__ = "nlp_conversation_transcripts"
    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(
        DATETIME(fsp=6),
        nullable=False,
        server_default=func.utc_timestamp(6),
    )
    session_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    message_uuid: Mapped[str] = mapped_column(String(128), nullable=False)
    parent_uuid: Mapped[str | None] = mapped_column(String(128))
    message_type: Mapped[str] = mapped_column(String(32), nullable=False)
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    content_json: Mapped[dict | list | str] = mapped_column(JSON, nullable=False)
    tool_json: Mapped[dict | None] = mapped_column(JSON)
    usage_json: Mapped[dict | None] = mapped_column(JSON)


class StorageAccountModel(TimestampedModel, Base):
    """One logical quota ledger per account, shared by every workspace."""

    __tablename__ = "nlp_storage_accounts"

    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(
        UUID, ForeignKey("nlp_users.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    core_used_bytes: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False, server_default="0")
    files_used_bytes: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False, server_default="0")
    core_reserved_bytes: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False, server_default="0")
    files_reserved_bytes: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False, server_default="0")
    files_reserved_items: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False, server_default="0")
    file_transfer_notification_version: Mapped[int] = mapped_column(
        BIGINT(unsigned=True), nullable=False, server_default="0"
    )
    core_quota_override_bytes: Mapped[int | None] = mapped_column(BIGINT(unsigned=True))
    files_quota_override_bytes: Mapped[int | None] = mapped_column(BIGINT(unsigned=True))
    max_file_override_bytes: Mapped[int | None] = mapped_column(BIGINT(unsigned=True))
    max_items_override: Mapped[int | None] = mapped_column(BIGINT(unsigned=True))
    last_reconciled_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6))


class StorageReservationModel(Base):
    """An auditable reservation that prevents concurrent quota oversubscription."""

    __tablename__ = "nlp_storage_reservations"
    __table_args__ = (
        Index("ix_nlp_storage_reservations_owner_status", "owner_user_id", "status"),
        Index("ix_nlp_storage_reservations_created", "created_at"),
    )

    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(
        UUID, ForeignKey("nlp_users.id", ondelete="CASCADE"), nullable=False
    )
    bucket: Mapped[str] = mapped_column(String(16), nullable=False)
    amount_bytes: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False)
    amount_items: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False, server_default="0")
    resource_type: Mapped[str] = mapped_column(String(64), nullable=False)
    resource_key: Mapped[str | None] = mapped_column(String(255))
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="reserved")
    reserved_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), server_default=func.utc_timestamp(6), nullable=False)
    finalized_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6))
    created_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), server_default=func.utc_timestamp(6), nullable=False)


class StorageQuotaAuditModel(Base):
    """Immutable audit record for administrator quota changes."""

    __tablename__ = "nlp_storage_quota_audits"
    __table_args__ = (
        Index("ix_nlp_storage_quota_audits_target_created", "target_user_id", "created_at"),
        Index("ix_nlp_storage_quota_audits_actor_created", "actor_user_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    actor_user_id: Mapped[str] = mapped_column(
        UUID, ForeignKey("nlp_users.id", ondelete="RESTRICT"), nullable=False
    )
    target_user_id: Mapped[str] = mapped_column(
        UUID, ForeignKey("nlp_users.id", ondelete="RESTRICT"), nullable=False
    )
    previous_values: Mapped[dict] = mapped_column(JSON, nullable=False)
    new_values: Mapped[dict] = mapped_column(JSON, nullable=False)
    reason: Mapped[str] = mapped_column(String(500), nullable=False, server_default="")
    created_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), server_default=func.utc_timestamp(6), nullable=False)


class UserFileModel(TimestampedModel, Base):
    """User-owned files and folders stored outside the conversation transcript."""

    __tablename__ = "nlp_user_files"
    __table_args__ = (
        UniqueConstraint("owner_user_id", "workspace_id", "upload_key", name="uq_nlp_user_files_upload_key"),
        Index("ix_nlp_user_files_owner_workspace_parent", "owner_user_id", "workspace_id", "parent_id"),
        Index("ix_nlp_user_files_owner_workspace_status", "owner_user_id", "workspace_id", "status"),
    )

    upload_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    origin: Mapped[str] = mapped_column(String(32), nullable=False, server_default="user")
    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(
        UUID, ForeignKey("nlp_users.id", ondelete="CASCADE"), nullable=False
    )
    workspace_id: Mapped[str] = mapped_column(
        UUID, ForeignKey("nlp_workspaces.id", ondelete="CASCADE"), nullable=False
    )
    parent_id: Mapped[str | None] = mapped_column(UUID, nullable=True, index=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    display_name: Mapped[str] = mapped_column(String(255), nullable=False)
    storage_key: Mapped[str | None] = mapped_column(String(512), nullable=True, unique=True)
    mime_type: Mapped[str | None] = mapped_column(String(128), nullable=True)
    size_bytes: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False, server_default="0")
    sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="active")
    deleted_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6), nullable=True, index=True)


class FileTransferModel(TimestampedModel, Base):
    """Durable consent request backed by an immutable staged file snapshot."""

    __tablename__ = "nlp_file_transfers"
    __table_args__ = (
        Index("ix_nlp_file_transfers_recipient_status_created", "recipient_user_id", "status", "created_at"),
        Index("ix_nlp_file_transfers_sender_status_created", "sender_user_id", "status", "created_at"),
        Index("ix_nlp_file_transfers_cleanup_status_created", "status", "created_at", "id"),
        Index("ix_nlp_file_transfers_status_expires", "status", "expires_at"),
        UniqueConstraint("sender_user_id", "idempotency_key", name="uq_nlp_file_transfers_sender_idempotency"),
    )

    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    sender_user_id: Mapped[str] = mapped_column(UUID, ForeignKey("nlp_users.id", ondelete="CASCADE"), nullable=False)
    recipient_user_id: Mapped[str] = mapped_column(UUID, ForeignKey("nlp_users.id", ondelete="CASCADE"), nullable=False)
    source_workspace_id: Mapped[str] = mapped_column(UUID, ForeignKey("nlp_workspaces.id", ondelete="RESTRICT"), nullable=False)
    recipient_workspace_id: Mapped[str] = mapped_column(UUID, ForeignKey("nlp_workspaces.id", ondelete="RESTRICT"), nullable=False)
    source_file_id: Mapped[str | None] = mapped_column(UUID, ForeignKey("nlp_user_files.id", ondelete="SET NULL"))
    original_name: Mapped[str] = mapped_column(String(255), nullable=False)
    mime_type: Mapped[str | None] = mapped_column(String(128))
    size_bytes: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    staging_key: Mapped[str] = mapped_column(String(512), nullable=False, unique=True)
    quota_reservation_id: Mapped[str] = mapped_column(UUID, ForeignKey("nlp_storage_reservations.id", ondelete="RESTRICT"), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="pending")
    recipient_seen_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6))
    responded_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6))
    staging_deleted_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6))
    accepted_file_id: Mapped[str | None] = mapped_column(UUID, ForeignKey("nlp_user_files.id", ondelete="SET NULL"))
    expires_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(64), nullable=False)


class FileDistributionModel(TimestampedModel, Base):
    """Teacher file distribution batches to all students, all users, or targeted groups."""

    __tablename__ = "nlp_file_distributions"
    __table_args__ = (
        Index("ix_nlp_file_distributions_teacher_created", "teacher_user_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    teacher_user_id: Mapped[str] = mapped_column(
        UUID, ForeignKey("nlp_users.id", ondelete="CASCADE"), nullable=False
    )
    source_file_id: Mapped[str | None] = mapped_column(
        UUID, ForeignKey("nlp_user_files.id", ondelete="SET NULL")
    )
    file_name: Mapped[str] = mapped_column(String(255), nullable=False)
    size_bytes: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False)
    target_type: Mapped[str] = mapped_column(String(32), nullable=False)
    target_value: Mapped[str | None] = mapped_column(String(128))
    target_label: Mapped[str] = mapped_column(String(255), nullable=False)
    direct_delivery: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="1")
    total_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    success_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    failed_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="completed")
    details_json: Mapped[str | None] = mapped_column(Text)



class MemoryDocumentModel(TimestampedModel, Base):
    __tablename__ = "nlp_memory_documents"
    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    user_id: Mapped[str] = mapped_column(UUID, nullable=False, index=True)
    workspace_id: Mapped[str] = mapped_column(UUID, nullable=False, index=True)
    scope: Mapped[str] = mapped_column(String(32), nullable=False)
    document_key: Mapped[str] = mapped_column(String(255), nullable=False)
    content_json: Mapped[dict | list | str] = mapped_column(JSON, nullable=False)
    revision: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False, server_default="0")


class ReleaseNoteModel(TimestampedModel, Base):
    """Single-source versioned changelog edited by developers and read by students."""

    __tablename__ = "nlp_release_notes"
    __table_args__ = (
        UniqueConstraint("version", name="uq_nlp_release_notes_version"),
        Index("ix_nlp_release_notes_status_released_at", "status", "released_at"),
    )

    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    version: Mapped[str] = mapped_column(String(32), nullable=False)
    released_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), nullable=False)
    notes_json: Mapped[list] = mapped_column(JSON, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="published")


class ReleaseNoteReadModel(Base):
    """Account-scoped receipts, shared across devices and workspaces."""

    __tablename__ = "nlp_release_note_reads"
    user_id: Mapped[str] = mapped_column(
        UUID, ForeignKey("nlp_users.id", ondelete="CASCADE"), primary_key=True
    )
    release_note_id: Mapped[str] = mapped_column(
        UUID, ForeignKey("nlp_release_notes.id", ondelete="CASCADE"), primary_key=True
    )
    read_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), nullable=False)


class MemoryArchiveModel(TimestampedModel, Base):
    __tablename__ = "nlp_memory_archives"
    __table_args__ = (UniqueConstraint("user_id", "workspace_id", "source_id", name="uq_nlp_memory_archive_source"),)
    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    user_id: Mapped[str] = mapped_column(UUID, nullable=False, index=True)
    workspace_id: Mapped[str] = mapped_column(UUID, nullable=False, index=True)
    session_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    source_id: Mapped[str] = mapped_column(String(128), nullable=False)
    cursor: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False)
    payload_json: Mapped[dict] = mapped_column(JSON, nullable=False)


class MemoryCursorModel(Base):
    __tablename__ = "nlp_memory_cursors"
    scope_key: Mapped[str] = mapped_column(String(255), primary_key=True)
    cursor: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False, server_default="0")


class ToolAuditModel(Base):
    __tablename__ = "nlp_tool_audits"
    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    turn_id: Mapped[str | None] = mapped_column(UUID, index=True)
    operation_id: Mapped[str | None] = mapped_column(String(128), index=True)
    tool_name: Mapped[str] = mapped_column(String(128), nullable=False)
    actor_id: Mapped[str | None] = mapped_column(UUID)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    request_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    result_json: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), server_default=func.utc_timestamp(6), nullable=False)


class RuntimeConfigVersionModel(Base):
    __tablename__ = "nlp_runtime_config_versions"
    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    scope: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    revision: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False)
    config_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), server_default=func.utc_timestamp(6), nullable=False)


class ObservabilityRecordModel(TimestampedModel, Base):
    """Append/upsert envelope store for traces, spans and telemetry events."""
    __tablename__ = "nlp_observability_records"
    __table_args__ = (UniqueConstraint("kind", "record_key", name="uq_nlp_observability_kind_record"),)

    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    record_key: Mapped[str] = mapped_column(String(128), nullable=False)
    trace_id: Mapped[str | None] = mapped_column(String(128), index=True)
    session_id: Mapped[str | None] = mapped_column(String(128), index=True)
    turn_id: Mapped[str | None] = mapped_column(String(128), index=True)
    status: Mapped[str | None] = mapped_column(String(32), index=True)
    payload_json: Mapped[dict] = mapped_column(JSON, nullable=False)


class ClassJoinRequestModel(TimestampedModel, Base):
    """Class join requests / approval flow (user management).

    Reuses the existing ``nlp_classrooms`` table as the class entity; only the
    approval request itself is modelled here.
    """

    __tablename__ = "nlp_class_join_requests"
    __table_args__ = (
        Index("ix_nlp_class_join_requests_class_status", "class_id", "status"),
        # MySQL has no partial unique index.  ``pending_key`` is populated only
        # while a request is pending, so historical approved/rejected rows can
        # coexist while concurrent pending submissions still have one winner.
        Index("uq_nlp_class_join_requests_pending_key", "pending_key", unique=True),
    )

    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    class_id: Mapped[str] = mapped_column(
        UUID, ForeignKey("nlp_classrooms.id", ondelete="CASCADE"), nullable=False, comment="关联 nlp_classrooms.id"
    )
    user_id: Mapped[str] = mapped_column(
        UUID, ForeignKey("nlp_users.id", ondelete="CASCADE"), nullable=False, comment="申请人"
    )
    pending_key: Mapped[str | None] = mapped_column(
        String(73, collation="ascii_bin"), nullable=True, comment="仅 pending 状态使用的并发唯一键"
    )
    student_number: Mapped[str | None] = mapped_column(String(32), nullable=True, comment="学生选填学号")
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default="pending", comment="pending / approved / rejected"
    )
    requested_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), server_default=func.utc_timestamp(6))
    reviewed_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6), nullable=True)
    reviewed_by: Mapped[str | None] = mapped_column(
        UUID, ForeignKey("nlp_users.id", ondelete="SET NULL")
    )

    cls: Mapped["ClassroomModel"] = relationship("ClassroomModel", foreign_keys=[class_id])
    user_: Mapped["UserModel"] = relationship("UserModel", foreign_keys=[user_id])
    reviewer: Mapped["UserModel | None"] = relationship("UserModel", foreign_keys=[reviewed_by])


class SandboxEnvironmentModel(TimestampedModel, Base):
    """Long-lived logical sandbox ownership; it never stores user code."""

    __tablename__ = "nlp_sandbox_environments"
    __table_args__ = (
        UniqueConstraint("owner_user_id", "workspace_id", name="uq_nlp_sandbox_environments_owner_workspace"),
        UniqueConstraint("id", "owner_user_id", name="uq_nlp_sandbox_environments_id_owner"),
        Index("ix_nlp_sandbox_environments_status_deadline", "status", "lease_deadline_at"),
    )

    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(
        UUID, ForeignKey("nlp_users.id", ondelete="RESTRICT"), nullable=False
    )
    # Legacy environments predate workspace ownership. New environments
    # always set this field; unscoped historical rows are never reused.
    workspace_id: Mapped[str | None] = mapped_column(
        UUID, ForeignKey("nlp_workspaces.id", name="fk_nlp_sandbox_environments_workspace", ondelete="RESTRICT"), nullable=True
    )
    resource_profile_id: Mapped[str] = mapped_column(String(64), nullable=False, server_default="python-base")
    profile_revision: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False, server_default="1")
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="ready")
    generation: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False, server_default="1")
    # Runtime rows are intentionally not represented by a hard foreign key here:
    # warm-pool runtimes can exist before they are claimed by an environment.
    active_runtime_id: Mapped[str | None] = mapped_column(UUID, nullable=True, index=True)
    last_active_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6), nullable=True)
    lease_deadline_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6), nullable=True)


class SandboxRuntimeInstanceModel(TimestampedModel, Base):
    """Runtime declaration only; Phase 0 does not create containers."""

    __tablename__ = "nlp_sandbox_runtime_instances"
    __table_args__ = (
        UniqueConstraint("external_runtime_id", name="uq_nlp_sandbox_runtime_external_id"),
        Index("ix_nlp_sandbox_runtime_state_profile", "state", "resource_profile_id"),
    )

    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    environment_id: Mapped[str | None] = mapped_column(
        UUID, ForeignKey("nlp_sandbox_environments.id", ondelete="SET NULL"), nullable=True, index=True
    )
    node_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    runtime_kind: Mapped[str] = mapped_column(String(32), nullable=False, server_default="unassigned")
    external_runtime_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    image_digest: Mapped[str | None] = mapped_column(String(255), nullable=True)
    resource_profile_id: Mapped[str] = mapped_column(String(64), nullable=False, server_default="python-base")
    state: Mapped[str] = mapped_column(String(16), nullable=False, server_default="creating")
    generation: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False, server_default="1")
    claim_nonce_hash: Mapped[str | None] = mapped_column(String(128), nullable=True)
    last_heartbeat_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6), nullable=True)
    failure_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)


class SandboxLeaseModel(TimestampedModel, Base):
    """A per-authentication-session grant to one user's environment."""

    __tablename__ = "nlp_sandbox_leases"
    __table_args__ = (
        UniqueConstraint("environment_id", "auth_session_id", name="uq_nlp_sandbox_leases_environment_session"),
        ForeignKeyConstraint(
            ["environment_id", "user_id"],
            ["nlp_sandbox_environments.id", "nlp_sandbox_environments.owner_user_id"],
            name="fk_nlp_sandbox_leases_environment_owner",
        ),
        Index("ix_nlp_sandbox_leases_session_state_expiry", "auth_session_id", "state", "expires_at"),
        Index("ix_nlp_sandbox_leases_user_state", "user_id", "state"),
    )

    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    environment_id: Mapped[str] = mapped_column(
        UUID, ForeignKey("nlp_sandbox_environments.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[str] = mapped_column(
        UUID, ForeignKey("nlp_users.id", ondelete="RESTRICT"), nullable=False
    )
    auth_session_id: Mapped[str] = mapped_column(
        UUID, ForeignKey("nlp_sessions.id", ondelete="RESTRICT"), nullable=False
    )
    runtime_instance_id: Mapped[str | None] = mapped_column(
        UUID, ForeignKey("nlp_sandbox_runtime_instances.id", ondelete="SET NULL"), nullable=True
    )
    workspace_id: Mapped[str] = mapped_column(
        UUID, ForeignKey("nlp_workspaces.id", ondelete="RESTRICT"), nullable=False
    )
    actor_type: Mapped[str] = mapped_column(String(16), nullable=False, server_default="browser")
    generation: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False, server_default="1")
    state: Mapped[str] = mapped_column(String(16), nullable=False, server_default="active")
    issued_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), server_default=func.utc_timestamp(6), nullable=False)
    renewed_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), nullable=False)
    released_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6), nullable=True)
    reason: Mapped[str | None] = mapped_column(String(128), nullable=True)


class SandboxExecutionModel(Base):
    """Execution audit envelope; code and stdout are deliberately excluded."""

    __tablename__ = "nlp_sandbox_executions"
    __table_args__ = (
        UniqueConstraint("id", "owner_user_id", name="uq_nlp_sandbox_executions_id_owner"),
        ForeignKeyConstraint(
            ["environment_id", "owner_user_id"],
            ["nlp_sandbox_environments.id", "nlp_sandbox_environments.owner_user_id"],
            name="fk_nlp_sandbox_executions_environment_owner",
        ),
        Index("ix_nlp_sandbox_executions_environment_created", "environment_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    environment_id: Mapped[str] = mapped_column(UUID, ForeignKey("nlp_sandbox_environments.id", ondelete="RESTRICT"), nullable=False)
    runtime_instance_id: Mapped[str | None] = mapped_column(UUID, ForeignKey("nlp_sandbox_runtime_instances.id", ondelete="SET NULL"), nullable=True)
    lease_id: Mapped[str | None] = mapped_column(UUID, ForeignKey("nlp_sandbox_leases.id", ondelete="SET NULL"), nullable=True)
    owner_user_id: Mapped[str] = mapped_column(UUID, ForeignKey("nlp_users.id", ondelete="RESTRICT"), nullable=False)
    workspace_id: Mapped[str] = mapped_column(UUID, ForeignKey("nlp_workspaces.id", ondelete="RESTRICT"), nullable=False)
    actor_type: Mapped[str] = mapped_column(String(16), nullable=False)
    request_id: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    code_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    generation: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6), nullable=True)
    exit_reason: Mapped[str | None] = mapped_column(String(128), nullable=True)
    resource_summary_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    trace_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    span_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    parent_span_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), server_default=func.utc_timestamp(6), nullable=False)


class SandboxClassroomQueueModel(Base):
    """Singleton row that serializes classroom queue admission."""

    __tablename__ = "nlp_sandbox_classroom_queue"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)


class SandboxClassroomTaskModel(Base):
    """Durable classroom submission, separate from the execution audit."""

    __tablename__ = "nlp_sandbox_classroom_tasks"
    __table_args__ = (
        UniqueConstraint("owner_user_id", "workspace_id", "request_key", name="uq_sandbox_classroom_request"),
        UniqueConstraint("active_owner_id", name="uq_sandbox_classroom_active_owner"),
        Index("ix_sandbox_classroom_dispatch", "status", "created_at", "id"),
        Index("ix_sandbox_classroom_expiry", "status", "wait_until"),
        Index("ix_sandbox_classroom_runner", "runner_id", "runner_epoch", "status"),
    )

    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(UUID, ForeignKey("nlp_users.id", ondelete="CASCADE"))
    workspace_id: Mapped[str] = mapped_column(UUID, ForeignKey("nlp_workspaces.id", ondelete="CASCADE"))
    auth_session_id: Mapped[str] = mapped_column(SESSION_IDENTIFIER)
    authorization_version: Mapped[int] = mapped_column(BIGINT(unsigned=True))
    active_owner_id: Mapped[str | None] = mapped_column(UUID)
    request_key: Mapped[str] = mapped_column(SESSION_IDENTIFIER)
    source: Mapped[str | None] = mapped_column(MEDIUMTEXT().with_variant(Text(), "sqlite"))
    source_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6))
    wait_until: Mapped[datetime] = mapped_column(DATETIME(fsp=6))
    attempt_id: Mapped[str | None] = mapped_column(UUID)
    runner_id: Mapped[str | None] = mapped_column(SESSION_IDENTIFIER)
    runner_epoch: Mapped[str | None] = mapped_column(SESSION_IDENTIFIER)
    input_hash: Mapped[str | None] = mapped_column(String(64))
    input_snapshot: Mapped[list[dict] | None] = mapped_column(JSON(none_as_null=True))
    claim_epoch: Mapped[int] = mapped_column(Integer, server_default="0")
    profile_version: Mapped[str] = mapped_column(String(32), server_default="python-base")
    execution_backend: Mapped[str] = mapped_column(String(32), server_default="resident_runner")
    attempt_deadline: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6))
    start_requested: Mapped[bool] = mapped_column(Boolean, server_default="0")
    output: Mapped[dict | None] = mapped_column(JSON)
    artifact_ids: Mapped[list[str] | None] = mapped_column(JSON)
    exit_reason: Mapped[str | None] = mapped_column(String(32))
    result_ack_pending: Mapped[bool] = mapped_column(Boolean, server_default="0")


class SandboxArtifactModel(Base):
    """Pointer-only artifact metadata; unsafe HTML is never trusted by the UI."""

    __tablename__ = "nlp_sandbox_artifacts"
    __table_args__ = (
        ForeignKeyConstraint(
            ["execution_id", "owner_user_id"],
            ["nlp_sandbox_executions.id", "nlp_sandbox_executions.owner_user_id"],
            name="fk_nlp_sandbox_artifacts_execution_owner",
        ),
        Index("ix_nlp_sandbox_artifacts_execution", "execution_id"),
    )

    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    execution_id: Mapped[str] = mapped_column(UUID, ForeignKey("nlp_sandbox_executions.id", ondelete="CASCADE"), nullable=False)
    owner_user_id: Mapped[str] = mapped_column(UUID, ForeignKey("nlp_users.id", ondelete="RESTRICT"), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    mime_type: Mapped[str] = mapped_column(String(128), nullable=False)
    locator: Mapped[str] = mapped_column(String(512), nullable=False)
    sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    size_bytes: Mapped[int] = mapped_column(BIGINT(unsigned=True), nullable=False, server_default="0")
    expires_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), server_default=func.utc_timestamp(6), nullable=False)


class AuthCodeModel(Base):
    """Shared (DB-backed) store for one-time verification codes.

    Replaces the previous in-process dicts so that captcha / email codes
    survive multi-instance deployments: the instance that generates a code
    and the instance that verifies it no longer need to be the same process.
    ``client_ip`` is recorded to enable server-side send-rate limiting.
    """

    __tablename__ = "nlp_auth_codes"
    __table_args__ = (
        UniqueConstraint("kind", "active_subject", name="uq_nlp_auth_codes_kind_subject"),
        Index("ix_nlp_auth_codes_kind_subject", "kind", "subject"),
        Index("ix_nlp_auth_codes_kind_ip_created", "kind", "client_ip", "created_at"),
    )

    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    subject: Mapped[str] = mapped_column(String(254), nullable=False)
    active_subject: Mapped[str | None] = mapped_column(
        String(254), Computed("CASE WHEN kind IN ('sms_history','sms_attempt') THEN NULL ELSE subject END", persisted=True),
    )
    code_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), nullable=False, index=True)
    client_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), server_default=func.utc_timestamp(6), nullable=False)


class EmailSendAuditModel(Base):
    """Immutable audit record for every verification-email send attempt."""

    __tablename__ = "nlp_email_send_audits"
    __table_args__ = (
        Index("ix_nlp_email_send_audits_email_created", "email", "created_at"),
        Index("ix_nlp_email_send_audits_ip_created", "client_ip", "created_at"),
    )

    id: Mapped[str] = mapped_column(UUID, primary_key=True)
    email: Mapped[str] = mapped_column(String(254), nullable=False)
    client_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False, server_default="sent")
    created_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), server_default=func.utc_timestamp(6), nullable=False)


for _table_name, _table_comment in TABLE_COMMENTS.items():
    table = Base.metadata.tables.get(_table_name)
    if table is not None:
        table.comment = _table_comment
