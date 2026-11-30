from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from core.identity import AuthenticatedPrincipal
from server.storage.distribution_service import FileDistributionService, DistributionPermissionError

def service(roles=("teacher",)):
    db = AsyncMock()
    principal = AuthenticatedPrincipal(user_id="t1", roles=frozenset(roles), workspace_ids=frozenset({"w1"}), permissions=frozenset({"*"}))
    return FileDistributionService(db, principal), db

def test_admin_rbac_does_not_grant_distribution():
    with pytest.raises(DistributionPermissionError):
        service(("admin",))

@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["all_students", "all_users", "all_guests", "all_admins", "all_teachers", "role", "students", "developers"])
async def test_teacher_cannot_use_global_targets(target):
    svc, db = service()
    with pytest.raises(DistributionPermissionError):
        await svc._resolve_recipients(target, "student")
    db.scalars.assert_not_awaited()

@pytest.mark.asyncio
async def test_teacher_cannot_send_to_foreign_classroom():
    svc, db = service()
    db.scalar.return_value = None
    with pytest.raises(DistributionPermissionError):
        await svc._resolve_recipients("classroom", "foreign")
    db.scalars.assert_not_awaited()

@pytest.mark.asyncio
async def test_teacher_direct_user_must_be_own_student():
    svc, db = service()
    db.scalar.side_effect = [SimpleNamespace(id="s1", display_name="S", identity_id="S1"), None]
    with pytest.raises(DistributionPermissionError):
        await svc._resolve_recipients("user", "S1")

@pytest.mark.asyncio
async def test_teacher_targets_do_not_expose_global_counts():
    svc, db = service()
    db.scalars.return_value = SimpleNamespace(all=lambda: [])
    targets = await svc.get_distribution_targets()
    assert targets["roles"] == []
    assert targets["summary"]["total_user_count"] == 0
    db.scalar.assert_not_awaited()


@pytest.mark.asyncio
async def test_real_class_membership_limits_teacher_population():
    from sqlalchemy import create_engine
    from server.infrastructure.mysql.models import ClassroomModel, ClassroomMemberModel, UserModel
    engine = create_engine("sqlite://")
    with engine.connect() as connection:
        for model in (ClassroomModel, ClassroomMemberModel, UserModel):
            columns = ", ".join(f'"{c.name}" TEXT' for c in model.__table__.columns)
            connection.exec_driver_sql(f'CREATE TABLE {model.__tablename__} ({columns})')
        connection.exec_driver_sql("INSERT INTO nlp_classrooms (id, workspace_id, name, status) VALUES ('own','w1','Own','active'),('foreign','w1','Foreign','active'),('closed','w1','Closed','inactive'),('other-space','w2','Other','active')")
        for class_id, user, role in [("own","t1","teacher"),("own","s1","student"),("own","t2","teacher"),("foreign","s2","student"),("foreign","t1","student"),("closed","t1","teacher"),("other-space","t1","teacher")]:
            connection.exec_driver_sql("INSERT INTO nlp_classroom_members (classroom_id,user_id,member_role,status) VALUES (?,?,?,'active')", (class_id,user,role))
        for user in ("s1", "s2", "t2"):
            connection.exec_driver_sql("INSERT INTO nlp_users (id,username,identity_id,display_name,status) VALUES (?,?,?,?,'active')", (user,user,user,user))
        class Database:
            async def scalars(self, query):
                rows = [SimpleNamespace(**dict(row)) for row in connection.execute(query).mappings()]
                return SimpleNamespace(all=lambda: rows)
            async def scalar(self, query):
                result = connection.execute(query)
                row = result.mappings().first()
                if row is None:
                    return None
                return SimpleNamespace(**dict(row)) if len(row) > 1 else next(iter(row.values()))
        svc, _ = service()
        svc.db = Database()
        targets = await svc.get_distribution_targets()
        assert [c["id"] for c in targets["classrooms"]] == ["own"]
        assert targets["classrooms"][0]["student_count"] == 1
        users, _ = await svc._resolve_recipients("classroom", "own")
        assert [u.id for u in users] == ["s1"]
        for class_id in ("foreign", "closed", "other-space"):
            with pytest.raises(DistributionPermissionError):
                await svc._resolve_recipients("classroom", class_id)
        users, _ = await svc._resolve_recipients("user", "s1")
        assert users[0].id == "s1"
        with pytest.raises(DistributionPermissionError):
            await svc._resolve_recipients("user", "s2")
    engine.dispose()


@pytest.mark.parametrize("roles,global_scope", [(("teacher","admin"), False), (("teacher","developer"), True)])
def test_mixed_roles_preserve_business_scope(roles, global_scope):
    svc, _ = service(roles)
    assert svc.is_global_distributor is global_scope
