import pytest
from dishka import AsyncContainer

from app.auth.commands.roles.update import RoleUpdateCommand, RoleUpdateCommandHandler
from app.auth.exceptions import InvalidRoleNameError, NotFoundRoleError
from app.core.services.auth.exceptions import AccessDeniedError


@pytest.mark.integration
@pytest.mark.auth
@pytest.mark.asyncio
class TestRoleUpdateCommand:

    @pytest.fixture
    async def handler(
        self,
        request_container: AsyncContainer
    ) -> RoleUpdateCommandHandler:
        return await request_container.get(RoleUpdateCommandHandler)

    async def test_update_role(
        self, handler, create_role, make_user_jwt, role_repository, role_blacklist
    ) -> None:
        role = await create_role()
        admin = make_user_jwt(role="super_admin", security_level=9)

        await handler.handle(
            RoleUpdateCommand(
                id=role.id,
                name="updated_role",
                description="Updated description",
                security_level=3,
                user_jwt_data=admin,
            )
        )

        assert await role_repository.get_by_name("test_role") is None
        updated_role = await role_repository.get_by_name("updated_role")
        assert updated_role is not None
        assert updated_role.id == role.id
        assert updated_role.description == "Updated description"
        assert updated_role.security_level == 3
        assert await role_blacklist.get_role_invalidation_time("updated_role") is not None

    async def test_update_description_only(self, handler, create_role, make_user_jwt, db_session) -> None:
        role = await create_role()
        admin = make_user_jwt(role="super_admin", security_level=9)

        await handler.handle(
            RoleUpdateCommand(
                id=role.id,
                name=None,
                description="Updated description",
                security_level=None,
                user_jwt_data=admin,
            )
        )

        await db_session.refresh(role)
        assert role.name == "test_role"
        assert role.security_level == 2
        assert role.description == "Updated description"

    @pytest.mark.parametrize(
        ("actor_role", "actor_level", "name", "level", "missing_role", "error"),
        [
            pytest.param("user", 9, None, None, False, AccessDeniedError, id="no-permission"),
            pytest.param("super_admin", 2, None, None, False, AccessDeniedError, id="current-level"),
            pytest.param("super_admin", 9, None, 9, False, AccessDeniedError, id="new-level"),
            pytest.param("super_admin", 9, None, 0, False, AccessDeniedError, id="zero-level"),
            pytest.param("super_admin", 9, "x", None, False, InvalidRoleNameError, id="invalid-name"),
            pytest.param("super_admin", 9, None, None, True, NotFoundRoleError, id="missing-role"),
        ],
    )
    async def test_errors(
        self, handler, create_role, make_user_jwt, role_blacklist,
        actor_role, actor_level, name, level, missing_role, error
    ) -> None:
        role = await create_role()
        actor = make_user_jwt(role=actor_role, security_level=actor_level)

        with pytest.raises(error):
            await handler.handle(
                RoleUpdateCommand(
                    id=0 if missing_role else role.id,
                    name=name,
                    description="Updated description",
                    security_level=level,
                    user_jwt_data=actor,
                )
            )

        assert role.name == "test_role"
        assert role.description == "Test role"
        assert role.security_level == 2
        assert await role_blacklist.get_role_invalidation_time(role.name) is None

    async def test_update_security_level_only(self, handler, create_role, make_user_jwt, db_session) -> None:
        role = await create_role()
        admin = make_user_jwt(role="super_admin", security_level=9)

        await handler.handle(
            RoleUpdateCommand(
                id=role.id,
                name=None,
                description=None,
                security_level=3,
                user_jwt_data=admin,
            )
        )

        await db_session.refresh(role)
        assert role.name == "test_role"
        assert role.description == "Test role"
        assert role.security_level == 3
