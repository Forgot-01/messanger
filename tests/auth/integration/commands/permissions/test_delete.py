import pytest
from dishka import AsyncContainer

from app.auth.commands.permissions.delete import DeletePermissionCommand, DeletePermissionCommandHandler
from app.auth.exceptions import NotFoundPermissionsError, ProtectedPermissionError
from app.core.services.auth.exceptions import AccessDeniedError


@pytest.mark.integration
@pytest.mark.auth
@pytest.mark.asyncio
class TestDeletePermissionCommand:

    @pytest.fixture
    async def handler(
        self,
        request_container: AsyncContainer
    ) -> DeletePermissionCommandHandler:
        return await request_container.get(DeletePermissionCommandHandler)

    async def test_delete_success(
        self, handler, get_user_jwt_data,
        permission_repository, create_permissions, permission_blacklist
    ) -> None:
        user, user_jwt_data = await get_user_jwt_data(role_name="super_admin")
        await create_permissions({"new:permission", })

        await handler.handle(
            DeletePermissionCommand(
                name="new:permission",
                user_jwt_data=user_jwt_data
            )
        )

        permission = await permission_repository.get_permission_by_name("new:permission")
        assert permission is None
        assert await permission_blacklist.get_permission_invalidation_time("new:permission") is not None

    async def test_delete_protected(
        self, handler, get_user_jwt_data, permission_blacklist,
        permission_repository
    ) -> None:
        user, user_jwt_data = await get_user_jwt_data(role_name="super_admin")

        with pytest.raises(ProtectedPermissionError):
            await handler.handle(
                DeletePermissionCommand(
                    name="system:manage_settings",
                    user_jwt_data=user_jwt_data
                )
            )

        assert await permission_blacklist.get_permission_invalidation_time("system:manage_settings") is None
        permission = await permission_repository.get_permission_by_name("system:manage_settings")
        assert permission is not None

    async def test_delete_without_permission(
        self, handler, make_user_jwt, create_permissions, permission_repository, permission_blacklist
    ) -> None:
        name = "test:delete"
        await create_permissions({name})
        actor = make_user_jwt(permissions=[name])

        with pytest.raises(AccessDeniedError):
            await handler.handle(DeletePermissionCommand(name=name, user_jwt_data=actor))

        assert await permission_repository.get_permission_by_name(name) is not None
        assert await permission_blacklist.get_permission_invalidation_time(name) is None

    async def test_delete_unknown_permission(self, handler, make_user_jwt, permission_blacklist) -> None:
        name = "test:unknown"
        admin = make_user_jwt(role="super_admin", security_level=9)

        with pytest.raises(NotFoundPermissionsError) as error:
            await handler.handle(DeletePermissionCommand(name=name, user_jwt_data=admin))

        assert error.value.missing == {name}
        assert await permission_blacklist.get_permission_invalidation_time(name) is None
