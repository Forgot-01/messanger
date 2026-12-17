import pytest
from dishka import AsyncContainer

from app.auth.commands.roles.create import CreateRoleCommand, CreateRoleCommandHandler
from app.auth.exceptions import (
    DuplicateRoleError,
    InvalidRoleNameError,
    NotFoundPermissionsError,
    ProtectedPermissionError,
)
from app.core.services.auth.exceptions import AccessDeniedError


@pytest.mark.integration
@pytest.mark.auth
@pytest.mark.asyncio
class TestCreateRoleCommand:

    @pytest.fixture
    async def handler(
        self,
        request_container: AsyncContainer
    ) -> CreateRoleCommandHandler:
        return await request_container.get(CreateRoleCommandHandler)

    async def test_create_role(
        self, handler, get_user_jwt_data, role_repository
    ) -> None:
        user, user_jwt_data = await get_user_jwt_data(role_name="super_admin")

        await handler.handle(
            CreateRoleCommand(
                role_name="Test",
                description="test for test",
                security_level=9,
                permissions=set(),
                user_jwt_data=user_jwt_data
            )
        )

        role = await role_repository.get_with_permission_by_name("Test")
        assert role is not None
        assert role.security_level == 9
        assert len(role.permissions) == 0


    async def test_errors(
        self, handler, get_user_jwt_data, role_repository
    ) -> None:
        user, user_jwt_data = await get_user_jwt_data(role_name="super_admin")

        with pytest.raises(DuplicateRoleError):
            await handler.handle(
                CreateRoleCommand(
                    role_name="super_admin",
                    description="test for test",
                    security_level=9,
                    permissions=set(),
                    user_jwt_data=user_jwt_data
                )
            )

        with pytest.raises(NotFoundPermissionsError):
            await handler.handle(
                CreateRoleCommand(
                    role_name="Tets",
                    description="test for test",
                    security_level=9,
                    permissions={"permission:not_found", },
                    user_jwt_data=user_jwt_data
                )
            )

    async def test_create_role_with_permissions(
        self, handler, make_user_jwt, role_repository
    ) -> None:
        actor = make_user_jwt(permissions=["role:create", "user:view"], security_level=5)

        await handler.handle(
            CreateRoleCommand(
                role_name="test_role",
                description="Read users",
                security_level=2,
                permissions={"user:view"},
                user_jwt_data=actor,
            )
        )

        role = await role_repository.get_with_permission_by_name("test_role")
        assert role is not None
        assert role.description == "Read users"
        assert role.security_level == 2
        assert {permission.name for permission in role.permissions} == {"user:view"}

    @pytest.mark.parametrize(
        ("actor_permissions", "role_name", "level", "role_permissions", "error"),
        [
            pytest.param([], "test_role", 2, set(), AccessDeniedError, id="no-role-create"),
            pytest.param(["role:create"], "x", 2, set(), InvalidRoleNameError, id="invalid-name"),
            pytest.param(["role:create"], "system_test", 2, set(), AccessDeniedError, id="system-name"),
            pytest.param(["role:create"], "test_role", 5, set(), AccessDeniedError, id="equal-level"),
            pytest.param(["role:create"], "test_role", 0, set(), AccessDeniedError, id="zero-level"),
            pytest.param(
                ["role:create"], "test_role", 2, {"role:create"}, ProtectedPermissionError, id="protected-permission"
            ),
            pytest.param(
                ["role:create"], "test_role", 2, {"user:view"}, AccessDeniedError, id="missing-actor-permission"
            ),
        ],
    )
    async def test_invalid_role(
        self, handler, make_user_jwt, role_repository,
        actor_permissions, role_name, level, role_permissions, error
    ) -> None:
        actor = make_user_jwt(permissions=actor_permissions, security_level=5)

        with pytest.raises(error):
            await handler.handle(
                CreateRoleCommand(
                    role_name=role_name,
                    description="Test role",
                    security_level=level,
                    permissions=role_permissions,
                    user_jwt_data=actor,
                )
            )

        assert await role_repository.get_by_name(role_name) is None
