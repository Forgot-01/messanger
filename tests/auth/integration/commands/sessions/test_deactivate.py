from uuid import UUID, uuid4

import pytest
from dishka import AsyncContainer

from app.auth.commands.sessions.deactivate_session import (
    UserDeactivateSessionCommand,
    UserDeactivateSessionCommandHandler,
)
from app.auth.dtos.user import AuthUserJWTData
from app.auth.exceptions import NotFoundOrInactiveSessionError
from app.auth.models.session import DeactivateSessionEvent


@pytest.mark.integration
@pytest.mark.auth
@pytest.mark.asyncio
class TestDeactivateCommand:

    @pytest.fixture
    async def handler(
        self,
        request_container: AsyncContainer
    ) -> UserDeactivateSessionCommandHandler:
        return await request_container.get(UserDeactivateSessionCommandHandler)

    @pytest.fixture
    async def get_data(
        self, get_user_and_token_group, auth_jwt_manager, session_repository
    ):
        user, token_group = await get_user_and_token_group()
        token = await auth_jwt_manager.validate_token(token_group.access_token)
        user_jwt_data = AuthUserJWTData.create_from_token(token)

        session = await session_repository.get_by_id(UUID(token.sid), with_device=True)

        return session, user_jwt_data

    async def test_deactivate_session_success(
        self, handler, get_data, db_session, mock_event_bus
    ) -> None:
        session, user_jwt_data = get_data

        await handler.handle(
            UserDeactivateSessionCommand(
                session_id=session.id,
                user_jwt_data=user_jwt_data,
            )
        )

        await db_session.refresh(session)
        assert session.is_active is False
        event = mock_event_bus.one_of_type(DeactivateSessionEvent)
        assert event.user_id == session.user_id
        assert event.device_id == str(session.device_id)


    async def test_deactivate_session_not_permmission(
        self, handler, get_data,
    ) -> None:
        session, user_jwt_data = get_data

        user_jwt_data.id = 999_999
        with pytest.raises(NotFoundOrInactiveSessionError):
            await handler.handle(
                UserDeactivateSessionCommand(
                    session_id=session.id,
                    user_jwt_data=user_jwt_data,
                )
            )

    async def test_deactivate_session_admin(
        self, handler, get_data,
    ) -> None:
        session, user_jwt_data = get_data

        user_jwt_data.id = 999_999
        user_jwt_data.permissions.append("user:update")

        await handler.handle(
            UserDeactivateSessionCommand(
                session_id=session.id,
                user_jwt_data=user_jwt_data,
            )
        )

        assert session.is_active is False

    async def test_deactivate_missing_session(self, handler, get_data, mock_event_bus) -> None:
        session, user_jwt_data = get_data
        mock_event_bus.clear()

        with pytest.raises(NotFoundOrInactiveSessionError):
            await handler.handle(
                UserDeactivateSessionCommand(session_id=uuid4(), user_jwt_data=user_jwt_data)
            )

        assert session.is_active
        assert mock_event_bus.published_events == []
