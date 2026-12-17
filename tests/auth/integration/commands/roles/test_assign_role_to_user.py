import pytest
from dishka import AsyncContainer

from app.auth.commands.roles.assign_role_to_user import AssignRoleCommand, AssignRoleCommandHandler
from app.auth.exceptions import NotFoundRoleError, NotFoundUserError
from app.core.services.auth.exceptions import AccessDeniedError
from app.core.utils import fromtimestamp


@pytest.mark.integration
@pytest.mark.auth
@pytest.mark.asyncio
class TestAssignRoleCommand:

    @pytest.fixture
    async def handler(
        self,
        request_container: AsyncContainer
    ) -> AssignRoleCommandHandler:
        return await request_container.get(AssignRoleCommandHandler)

    @pytest.fixture
    async def user_with_role(self, create_user, create_role):
        user = await create_user()
        role = await create_role()
        return user, role

    async def test_assign_role(
        self, handler, user_with_role, make_user_jwt, db_session, token_blacklist_repository
    ) -> None:
        user, role = user_with_role
        admin = make_user_jwt(role="super_admin", security_level=9)

        await handler.handle(
            AssignRoleCommand(
                assign_to_user=user.id,
                role_name=role.name,
                user_jwt_data=admin,
            )
        )

        await db_session.refresh(user, attribute_names=["roles"])
        assert role in user.roles
        assert await token_blacklist_repository.get_user_blacklist(user.id) != fromtimestamp(0)

    @pytest.mark.parametrize(
        ("actor_role", "actor_level", "missing_role", "missing_user", "error"),
        [
            pytest.param("user", 9, False, False, AccessDeniedError, id="no-permission"),
            pytest.param("super_admin", 2, False, False, AccessDeniedError, id="equal-level"),
            pytest.param("super_admin", 1, False, False, AccessDeniedError, id="lower-level"),
            pytest.param("super_admin", 9, True, False, NotFoundRoleError, id="missing-role"),
            pytest.param("super_admin", 9, False, True, NotFoundUserError, id="missing-user"),
        ],
    )
    async def test_errors(
        self, handler, user_with_role, make_user_jwt, token_blacklist_repository,
        actor_role, actor_level, missing_role, missing_user, error
    ) -> None:
        user, role = user_with_role
        actor = make_user_jwt(role=actor_role, security_level=actor_level)
        role_name = "missing_role" if missing_role else role.name

        with pytest.raises(error):
            await handler.handle(
                AssignRoleCommand(
                    assign_to_user=0 if missing_user else user.id,
                    role_name=role_name,
                    user_jwt_data=actor,
                )
            )

        assert role not in user.roles
        assert await token_blacklist_repository.get_user_blacklist(user.id) == fromtimestamp(0)
