from datetime import timedelta
from uuid import UUID

import jwt
import pytest
from dishka import AsyncContainer

from app.auth.commands.auth.refresh_token import RefreshTokenCommand, RefreshTokenCommandHandler
from app.auth.exceptions import (
    NotFoundOrInactiveSessionError,
    NotFoundUserError,
    TokenInBlacklistError,
    UserInactiveError,
)
from app.core.services.auth.dto import JwtTokenType
from app.core.services.auth.exceptions import ExpiredTokenError, InvalidTokenError
from app.core.utils import now_utc


@pytest.mark.integration
@pytest.mark.auth
@pytest.mark.asyncio
class TestRefreshTokenAuthCommand:
    @pytest.fixture
    async def handler(
        self,
        request_container: AsyncContainer,
    ) -> RefreshTokenCommandHandler:
        return await request_container.get(RefreshTokenCommandHandler)

    async def test_refresh_token_success(
        self,
        handler,
        session_repository,
        auth_jwt_manager,
        get_user_and_token_group
    ) -> None:
        user, token_group = await get_user_and_token_group()

        old_token = await auth_jwt_manager.validate_token(token_group.access_token)
        old_session = await session_repository.get_by_id(UUID(old_token.sid), with_device=True)

        assert old_session.is_active
        assert str(old_session.ip_address) == "127.0.0.1"
        assert old_session.last_ip_address == old_session.ip_address

        refresh_token_group = await handler.handle(
            RefreshTokenCommand(refresh_token=token_group.refresh_token, ip_address="127.0.1.1")
        )

        token = await auth_jwt_manager.validate_token(refresh_token_group.access_token)
        session = await session_repository.get_by_id(UUID(token.sid), with_device=True)

        assert session.is_active
        assert str(session.last_ip_address) == "127.0.1.1"
        assert session.last_activity >= old_session.last_activity

    async def test_rotation_refresh(
        self,
        handler,
        session_repository,
        auth_jwt_manager,
        get_user_and_token_group,
    ) -> None:
        user, token_group = await get_user_and_token_group()

        refresh_token_group = await handler.handle(
            RefreshTokenCommand(refresh_token=token_group.refresh_token, ip_address="127.0.1.1")
        )

        with pytest.raises(TokenInBlacklistError):
            await handler.handle(
                RefreshTokenCommand(refresh_token=token_group.refresh_token, ip_address="127.0.1.1")
            )

        assert refresh_token_group
        token = await auth_jwt_manager.validate_token(refresh_token_group.access_token)
        session = await session_repository.get_by_id(UUID(token.sid), with_device=True)

        assert not session.is_active
        with pytest.raises(NotFoundOrInactiveSessionError):
            await handler.handle(
                RefreshTokenCommand(refresh_token=token_group.refresh_token, ip_address="127.0.1.1")
            )

    async def test_user_blacklist(
        self,
        handler,
        token_blacklist_repository,
        get_user_and_token_group,
    ) -> None:
        user, token_group = await get_user_and_token_group()

        await token_blacklist_repository.add_user(user.id)
        with pytest.raises(TokenInBlacklistError):
            await handler.handle(
                RefreshTokenCommand(refresh_token=token_group.refresh_token, ip_address="127.0.1.1")
            )

    async def test_role_blacklist(
        self,
        handler,
        role_blacklist,
        get_user_and_token_group,
    ) -> None:
        user, token_group = await get_user_and_token_group(role_name="user")

        await role_blacklist.invalidate_role("user")
        with pytest.raises(TokenInBlacklistError):
            await handler.handle(
                RefreshTokenCommand(refresh_token=token_group.refresh_token, ip_address="127.0.1.1")
            )

    async def test_permission_blacklist(
        self,
        handler,
        permission_blacklist,
        get_user_and_token_group
    ) -> None:
        user, token_group = await get_user_and_token_group(permission_names={"user:update", })

        await permission_blacklist.invalidate_permission("user:update")
        with pytest.raises(TokenInBlacklistError):
            await handler.handle(
                RefreshTokenCommand(refresh_token=token_group.refresh_token, ip_address="127.0.1.1")
            )

    async def test_invalid_token(
        self,
        handler,
    ) -> None:
        refresh_invalid_token = jwt.encode(
            {
                "sub": "1",
                "roles": ["admin"]
            }, "invalid_secret_key_for_testing_32", algorithm="HS256"
        )
        with pytest.raises(InvalidTokenError):
            await handler.handle(
                RefreshTokenCommand(refresh_token=refresh_invalid_token, ip_address="127.0.0.1")
            )

    async def test_refresh_inactive_user(
        self,
        handler,
        get_user_and_token_group,
        update_user
    ) -> None:
        user, token_group = await get_user_and_token_group(role_name="user")

        await update_user(user, is_active=False)

        with pytest.raises(UserInactiveError):
            await handler.handle(
                RefreshTokenCommand(refresh_token=token_group.refresh_token, ip_address="127.0.0.1")
            )

    async def test_refresh_with_access_token(self, handler, get_user_and_token_group) -> None:
        _, tokens = await get_user_and_token_group()

        with pytest.raises(InvalidTokenError):
            await handler.handle(RefreshTokenCommand(refresh_token=tokens.access_token, ip_address="127.0.0.1"))

    async def test_refresh_with_expired_token(
        self, handler, get_user_and_token_group, auth_jwt_manager
    ) -> None:
        _, tokens = await get_user_and_token_group()
        payload = auth_jwt_manager.decode(tokens.refresh_token)
        payload["exp"] = (now_utc() - timedelta(seconds=1)).timestamp()

        with pytest.raises(ExpiredTokenError):
            await handler.handle(RefreshTokenCommand(refresh_token=auth_jwt_manager.encode(payload), ip_address="127.0.0.1"))

    @pytest.mark.parametrize("session_deleted", [False, True], ids=["inactive", "missing"])
    async def test_refresh_without_active_session(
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
            await handler.handle(RefreshTokenCommand(refresh_token=tokens.refresh_token, ip_address="127.0.0.1"))

    async def test_refresh_none_token(self, handler) -> None:
        with pytest.raises(InvalidTokenError):
            await handler.handle(RefreshTokenCommand(refresh_token=None, ip_address="127.0.0.1"))

    async def test_refresh_deleted_user(
        self, handler, get_user_and_token_group, db_session
    ) -> None:
        user, tokens = await get_user_and_token_group()
        user.soft_delete()
        await db_session.commit()

        with pytest.raises(NotFoundUserError):
            await handler.handle(RefreshTokenCommand(refresh_token=tokens.refresh_token, ip_address="127.0.0.1"))
