from unittest.mock import AsyncMock

import pytest
from dishka import AsyncContainer

from app.auth.commands.users.register import RegisterCommand, RegisterCommandHandler
from app.auth.config import auth_config
from app.auth.dtos.user import UserDTO
from app.auth.exceptions import DuplicateUserError, InvalidUsernameError, NotFoundRoleError, PasswordMismatchError
from app.auth.models.role_permission import RolesEnum
from app.auth.models.user import CreatedUserEvent
from app.auth.repositories.role import RoleRepository


@pytest.mark.integration
@pytest.mark.auth
@pytest.mark.asyncio
class TestRegisterCommand:

    @pytest.fixture
    async def handler(
        self,
        request_container: AsyncContainer
    ) -> RegisterCommandHandler:
        return await request_container.get(RegisterCommandHandler)

    async def test_register_success(
        self,
        handler,
        user_repository,
        hash_service,
        mock_event_bus,
    ) -> None:
        user: UserDTO = await handler.handle(
            RegisterCommand(
                username="forgot",
                email="base@gmail.com",
                password="TestPass1234!",
                password_repeat="TestPass1234!"
            )
        )

        assert user.username == "forgot"
        assert user.email == "base@gmail.com"
        assert len(user.roles) == 1
        assert user.roles[0].name == RolesEnum.STANDARD_USER.value.name
        assert user.is_active == auth_config.USER_IS_ACTIVE
        assert user.is_verified is False
        stored_user = await user_repository.get_by_email(user.email)
        assert stored_user is not None
        assert stored_user.id == user.id
        assert stored_user.password_hash is not None
        assert await hash_service.verify_password("TestPass1234!", stored_user.password_hash)
        event = mock_event_bus.one_of_type(CreatedUserEvent)
        assert event.email == user.email
        assert event.username == user.username

    async def test_errors(
        self, handler, create_user, user_repository,
    ) -> None:
        await create_user(
            username="forgot",
            email="base@gmail.com",
        )

        with pytest.raises(DuplicateUserError):
            await handler.handle(
                RegisterCommand(
                    username="FoRgOt",
                    email="unique@gmail.com",
                    password="TestPass1234!",
                    password_repeat="TestPass1234!"
                )
            )

        with pytest.raises(InvalidUsernameError):
            await handler.handle(
                RegisterCommand(
                    username="system",
                    email="unique@gmail.com",
                    password="TestPass1234!",
                    password_repeat="TestPass1234!"
                )
            )

        with pytest.raises(DuplicateUserError):
            await handler.handle(
                RegisterCommand(
                    username="unique",
                    email="base@gmail.com",
                    password="TestPass1234!",
                    password_repeat="TestPass1234!"
                )
            )

        with pytest.raises(PasswordMismatchError):
            await handler.handle(
                RegisterCommand(
                    username="unique",
                    email="unique@gmail.com",
                    password="TestPass1234!",
                    password_repeat="MissMatchTestPass1234!"
                )
            )

        assert await user_repository.get_by_email("unique@gmail.com") is None

    async def test_register_without_default_role(
        self, handler, monkeypatch, user_repository, mock_event_bus
    ) -> None:
        monkeypatch.setattr(RoleRepository, "get_with_permission_by_name", AsyncMock(return_value=None))
        email = "test@example.com"

        with pytest.raises(NotFoundRoleError):
            await handler.handle(
                RegisterCommand(
                    username="test_user",
                    email=email,
                    password="TestPass1234!",
                    password_repeat="TestPass1234!",
                )
            )

        assert await user_repository.get_by_email(email) is None
        assert mock_event_bus.published_events == []

