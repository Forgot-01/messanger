import pytest
from dishka import AsyncContainer

from app.auth.commands.permissions.remove_permission_user import (
    DeletePermissionToUserCommand,
    DeletePermissionToUserCommandHandler,
)
from app.auth.exceptions import NotFoundPermissionsError, NotFoundUserError
from app.core.services.auth.exceptions import AccessDeniedError
from app.core.utils import fromtimestamp


@pytest.mark.integration
@pytest.mark.auth
@pytest.mark.asyncio
class TestRemovePermissionToUserCommand:

    @pytest.fixture
    async def handler(
        self,
        request_container: AsyncContainer
    ) -> DeletePermissionToUserCommandHandler:
        return await request_container.get(DeletePermissionToUserCommandHandler)


    async def test_remove_success(
        self, handler, get_user_jwt_data, create_permissions, token_blacklist_repository
    ) -> None:
        user, user_jwt_data = await get_user_jwt_data(role_name="system_admin")
        await create_permissions({"test:create", }, user)

        await handler.handle(
            DeletePermissionToUserCommand(
                user_id=user.id,
                permissions={"test:create", },
                user_jwt_data=user_jwt_data,
            )
        )

        assert all(
            permission.name != "test:create" for permission in user.permissions
        )
        assert await token_blacklist_repository.get_user_blacklist(user.id) != fromtimestamp(float("0"))



    async def test_remove_permissions(
        self, handler, get_user_jwt_data, create_permissions, token_blacklist_repository
    ) -> None:
        permissions = {"test:create", "test:update", "test:delete"}
        user, user_jwt_data = await get_user_jwt_data(role_name="system_admin")
        await create_permissions(permissions, user)

        await handler.handle(
            DeletePermissionToUserCommand(
                permissions=permissions,
                user_id=user.id,
                user_jwt_data=user_jwt_data
            )
        )

        assert len([True for permission in user.permissions if permission.name in permissions]) == 0
        assert await token_blacklist_repository.get_user_blacklist(user.id) != fromtimestamp(float("0"))
        assert len(user.permissions) == 0

    async def test_not_found_permission(
        self, handler, get_user_jwt_data, create_permissions, token_blacklist_repository
    ) -> None:
        not_found_permissions = {"test:update", "test:delete"}
        user, user_jwt_data = await get_user_jwt_data(role_name="system_admin")
        await create_permissions({"test:create", }, user)

        with pytest.raises(NotFoundPermissionsError) as error:
            await handler.handle(
                DeletePermissionToUserCommand(
                    permissions=not_found_permissions,
                    user_id=user.id,
                    user_jwt_data=user_jwt_data
                )
            )
        assert error.value.missing == not_found_permissions

        assert await token_blacklist_repository.get_user_blacklist(user.id) == fromtimestamp(float("0"))

    @pytest.mark.parametrize(
        ("actor_permissions", "missing_user", "error"),
        [
            pytest.param(["user:update"], False, AccessDeniedError, id="no-permission-update"),
            pytest.param(["permission:update"], False, AccessDeniedError, id="no-user-update"),
            pytest.param(["user:update", "permission:update"], True, NotFoundUserError, id="missing-user"),
        ],
    )
    async def test_rejected_removal(
        self, handler, create_user, create_permissions, make_user_jwt, token_blacklist_repository,
        actor_permissions, missing_user, error
    ) -> None:
        user = await create_user()
        await create_permissions({"test:create"}, user=user)
        actor = make_user_jwt(permissions=actor_permissions)

        with pytest.raises(error):
            await handler.handle(
                DeletePermissionToUserCommand(
                    permissions={"test:create"},
                    user_id=0 if missing_user else user.id,
                    user_jwt_data=actor,
                )
            )

        assert {permission.name for permission in user.permissions} == {"test:create"}
        assert await token_blacklist_repository.get_user_blacklist(user.id) == fromtimestamp(0)

    async def test_permission_not_assigned(
        self, handler, create_user, create_permissions, make_user_jwt, token_blacklist_repository
    ) -> None:
        user = await create_user()
        await create_permissions({"test:create"})
        admin = make_user_jwt(role="super_admin", security_level=9)

        with pytest.raises(NotFoundPermissionsError) as error:
            await handler.handle(
                DeletePermissionToUserCommand(
                    permissions={"test:create"},
                    user_id=user.id,
                    user_jwt_data=admin,
                )
            )

        assert error.value.missing == {"test:create"}
        assert not user.permissions
        assert await token_blacklist_repository.get_user_blacklist(user.id) == fromtimestamp(0)
