
from datetime import timedelta
from uuid import UUID

import pytest
from dishka import AsyncContainer

from app.auth.commands.auth.logout import LogoutCommand, LogoutCommandHandler
from app.auth.exceptions import NotFoundOrInactiveSessionError, TokenInBlacklistError
from app.auth.models.session import DeactivateSessionEvent
from app.core.services.auth.dto import JwtTokenType
from app.core.services.auth.exceptions import ExpiredTokenError, InvalidTokenError
from app.core.utils import now_utc


@pytest.mark.integration
@pytest.mark.auth
@pytest.mark.asyncio
class TestLogoutAuthCommand:

    @pytest.fixture
    async def handler(
        self,
        request_container: AsyncContainer
    ) -> LogoutCommandHandler:
        return await request_container.get(LogoutCommandHandler)

    async def test_logout_success(
        self,
        handler,
        session_repository,
        auth_jwt_manager,
        get_user_and_token_group,
        mock_event_bus,
    ) -> None:
        user, token_group = await get_user_and_token_group()

        await handler.handle(
            LogoutCommand(
                refresh_token=token_group.refresh_token
            )
        )

        token = await auth_jwt_manager.validate_token(token_group.refresh_token, JwtTokenType.REFRESH)
        session = await session_repository.get_by_id(UUID(token.sid))
        assert session
        assert not session.is_active
        event = mock_event_bus.one_of_type(DeactivateSessionEvent)
        assert event.user_id == user.id
        assert event.device_id == str(session.device_id)

        with pytest.raises(TokenInBlacklistError):
            await handler.handle(
                LogoutCommand(refresh_token=token_group.refresh_token)
            )

    async def test_logout_invalid_token(
        self,
        handler: LogoutCommandHandler,
    ) -> None:
        with pytest.raises(InvalidTokenError):
            await handler.handle(LogoutCommand(refresh_token="invalid_token"))

    async def test_logout_none_token(
        self,
        handler: LogoutCommandHandler,
    ) -> None:
        with pytest.raises(InvalidTokenError):
            await handler.handle(LogoutCommand(refresh_token=None))

    async def test_logout_with_access_token(self, handler, get_user_and_token_group) -> None:
        _, tokens = await get_user_and_token_group()

        with pytest.raises(InvalidTokenError):
            await handler.handle(LogoutCommand(refresh_token=tokens.access_token))

    async def test_logout_with_expired_token(
        self, handler, get_user_and_token_group, auth_jwt_manager
    ) -> None:
        _, tokens = await get_user_and_token_group()
        payload = auth_jwt_manager.decode(tokens.refresh_token)
        payload["exp"] = (now_utc() - timedelta(seconds=1)).timestamp()

        with pytest.raises(ExpiredTokenError):
            await handler.handle(LogoutCommand(refresh_token=auth_jwt_manager.encode(payload)))

    @pytest.mark.parametrize("session_deleted", [False, True], ids=["inactive", "missing"])
    async def test_logout_without_active_session(
        self, handler, get_user_and_token_group, auth_jwt_manager, session_repository, db_session,
        session_deleted
    ) -> None:
        _, tokens = await get_user_and_token_group()
        token = await auth_jwt_manager.validate_token(tokens.refresh_token, JwtTokenType.REFRESH)
        session = await session_repository.get_by_id(UUID(token.sid))
        assert session is not None
        if session_deleted:
            await db_session.delete(session)
        else:
            session.deactivate()
        await db_session.commit()

        with pytest.raises(NotFoundOrInactiveSessionError):
            await handler.handle(LogoutCommand(refresh_token=tokens.refresh_token))
