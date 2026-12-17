import pytest
from dishka import AsyncContainer

from app.auth.commands.roles.add_permissions import AddPermissionRoleCommand, AddPermissionRoleCommandHandler
from app.auth.exceptions import NotFoundPermissionsError, NotFoundRoleError
from app.core.services.auth.exceptions import AccessDeniedError


@pytest.mark.integration
@pytest.mark.auth
@pytest.mark.asyncio
class TestAddPermissionRoleCommand:

    @pytest.fixture
    async def handler(
        self,
        request_container: AsyncContainer
    ) -> AddPermissionRoleCommandHandler:
        return await request_container.get(AddPermissionRoleCommandHandler)

    @pytest.fixture
    async def role(self, create_role):
        return await create_role(permission_names={"role:view"})

    async def test_add_permissions(
        self, handler, role, make_user_jwt, db_session, role_blacklist
    ) -> None:
        admin = make_user_jwt(role="super_admin", security_level=9)

        await handler.handle(
            AddPermissionRoleCommand(
                role_name=role.name,
                permissions={"user:view"},
                user_jwt_data=admin,
            )
        )

        await db_session.refresh(role, attribute_names=["permissions"])
        assert {permission.name for permission in role.permissions} == {"role:view", "user:view"}
        assert await role_blacklist.get_role_invalidation_time(role.name) is not None

    @pytest.mark.parametrize(
        ("actor_role", "actor_level", "role_name", "permissions", "error"),
        [
            pytest.param("user", 9, "test_role", {"user:view"}, AccessDeniedError, id="no-permission"),
            pytest.param("super_admin", 2, "test_role", {"user:view"}, AccessDeniedError, id="equal-level"),
            pytest.param("super_admin", 9, "missing_role", {"user:view"}, NotFoundRoleError, id="missing-role"),
            pytest.param(
                "super_admin", 9, "test_role", {"user:view", "test:missing"},
                NotFoundPermissionsError, id="missing-permission"
            ),
        ],
    )
    async def test_errors(
        self, handler, role, make_user_jwt, role_blacklist,
        actor_role, actor_level, role_name, permissions, error
    ) -> None:
        actor = make_user_jwt(role=actor_role, security_level=actor_level)

        with pytest.raises(error) as exc_info:
            await handler.handle(
                AddPermissionRoleCommand(
                    role_name=role_name,
                    permissions=permissions,
                    user_jwt_data=actor,
                )
            )

        if error is NotFoundPermissionsError:
            assert exc_info.value.missing == {"test:missing"}
        assert {permission.name for permission in role.permissions} == {"role:view"}
        assert await role_blacklist.get_role_invalidation_time(role.name) is None
