from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from dishka import AsyncContainer

from app.auth.commands.auth.oauth import ProcessOAuthCallbackCommand, ProcessOAuthCallbackCommandHandler
from app.auth.config import auth_config
from app.auth.dtos.device import OAuthInfo
from app.auth.exceptions import (
    InvalidOAuthProviderError,
    LinkedAnotherUserOAuthError,
    NotFoundRoleError,
    NotFoundUserError,
    OAuthInactiveError,
    OAuthProviderUnavailableError,
    OAuthStateNotFoundError,
    UserInactiveError,
)
from app.auth.models.oauth import OAuthAccount, OAuthProviderEnum
from app.auth.models.session import NewSessionEvent
from app.auth.models.user import VerifiedUserEvent
from app.auth.repositories.role import RoleRepository
from app.core.services.auth.dto import JwtTokenType
from app.core.utils import now_utc


@pytest.mark.integration
@pytest.mark.auth
@pytest.mark.asyncio
class TestProcessOAuthCallbackCommand:

    @pytest.fixture
    async def handler(
        self,
        request_container: AsyncContainer
    ) -> ProcessOAuthCallbackCommandHandler:
        return await request_container.get(ProcessOAuthCallbackCommandHandler)

    @pytest.fixture
    def create_oauth_account(self, oauth_account_repository, oauth_provider, db_session):
        async def create(user_id: int, is_active: bool = True) -> OAuthAccount:
            info = oauth_provider.user_info
            account = OAuthAccount(
                provider=OAuthProviderEnum.GOOGLE,
                provider_email=info.email,
                provider_user_id=info.provider_user_id,
                user_id=user_id,
                is_active=is_active,
            )
            await oauth_account_repository.create(account)
            await db_session.commit()
            return account

        return create

    async def test_first_and_repeat_login(
        self, handler, create_oauth_state, oauth_provider, oauth_account_repository,
        auth_jwt_manager, user_repository, session_repository, mock_event_bus,
        oauth_authorize_command, oauth_code_repository, redis_client, monkeypatch
    ) -> None:
        monkeypatch.setattr(auth_config, "USER_IS_ACTIVE", True)
        state = await create_oauth_state()
        state_data = await redis_client.get(f"oauth:state:{state}")
        assert state_data is not None
        state_info = OAuthInfo.model_validate_json(state_data)

        tokens = await handler.handle(ProcessOAuthCallbackCommand(provider="google", code="first", state=state))

        access = await auth_jwt_manager.validate_token(tokens.access_token)
        refresh = await auth_jwt_manager.validate_token(tokens.refresh_token, JwtTokenType.REFRESH)
        assert access.sub == refresh.sub
        assert access.sid == refresh.sid
        user = await user_repository.get_user_with_permission_by_id(int(access.sub))
        assert user is not None
        assert user.is_verified
        assert user.email == oauth_provider.user_info.email
        assert user.username == oauth_provider.user_info.username
        assert {role.name for role in user.roles} == {"user"}

        accounts = await oauth_account_repository.get_by_user_id(user.id)
        assert len(accounts) == 1
        assert accounts[0].provider_user_id == oauth_provider.user_info.provider_user_id
        assert accounts[0].provider_email == user.email

        session = await session_repository.get_by_id(UUID(access.sid))
        assert session is not None
        assert session.is_active
        assert session.user_id == user.id
        assert str(session.device_id) == access.did
        assert session.device.did == oauth_authorize_command.device_id
        assert await oauth_code_repository.getdel_oauth_info(state) is None
        assert mock_event_bus.one_of_type(VerifiedUserEvent)
        assert mock_event_bus.one_of_type(NewSessionEvent)

        second_state = await create_oauth_state()
        second_tokens = await handler.handle(
            ProcessOAuthCallbackCommand(provider="google", code="second", state=second_state)
        )

        second_access = await auth_jwt_manager.validate_token(second_tokens.access_token)
        assert second_access.sub == access.sub
        assert second_access.did == access.did
        assert second_access.sid != access.sid
        assert not session.is_active
        assert len(await oauth_account_repository.get_by_user_id(user.id)) == 1
        assert len(mock_event_bus.of_type(VerifiedUserEvent)) == 1
        assert len(mock_event_bus.of_type(NewSessionEvent)) == 2
        assert oauth_provider.exchanged_codes == ["first", "second"]
        assert oauth_provider.received_verifiers[0] == state_info.code_verifier

    async def test_connect_existing_user(
        self, handler, create_user, create_oauth_state, oauth_account_repository,
        oauth_provider, auth_jwt_manager
    ) -> None:
        user = await create_user()

        for code in ("connect", "reconnect"):
            state = await create_oauth_state(user_id=user.id)
            tokens = await handler.handle(ProcessOAuthCallbackCommand(provider="google", code=code, state=state))
            assert (await auth_jwt_manager.validate_token(tokens.access_token)).sub == str(user.id)

        accounts = await oauth_account_repository.get_by_user_id(user.id)
        assert len(accounts) == 1
        assert accounts[0].provider_email == oauth_provider.user_info.email
        assert accounts[0].provider_user_id == oauth_provider.user_info.provider_user_id

    async def test_state_can_only_be_used_once(
        self, handler, create_oauth_state, oauth_provider, create_user, create_oauth_account
    ) -> None:
        user = await create_user()
        await create_oauth_account(user.id)
        state = await create_oauth_state()
        command = ProcessOAuthCallbackCommand(provider="google", code="first", state=state)
        await handler.handle(command)

        with pytest.raises(OAuthStateNotFoundError):
            await handler.handle(command)

        assert oauth_provider.exchanged_codes == ["first"]

    @pytest.mark.parametrize(
        ("code", "provider", "state_status", "error"),
        [
            pytest.param(None, "google", "valid", OAuthProviderUnavailableError, id="missing-code"),
            pytest.param("code", "google", "missing", OAuthStateNotFoundError, id="unknown-state"),
            pytest.param("code", "google", "expired", OAuthStateNotFoundError, id="expired-state"),
            pytest.param("code", "github", "valid", InvalidOAuthProviderError, id="wrong-provider"),
        ],
    )
    async def test_invalid_callback(
        self, handler, create_oauth_state, oauth_provider, redis_client, user_repository,
        code, provider, state_status, error
    ) -> None:
        state = "unknown" if state_status == "missing" else await create_oauth_state()
        if state_status == "expired":
            assert await redis_client.pexpire(f"oauth:state:{state}", 0)

        with pytest.raises(error):
            await handler.handle(ProcessOAuthCallbackCommand(provider=provider, code=code, state=state))

        assert oauth_provider.exchanged_codes == []
        assert await user_repository.get_by_email(oauth_provider.user_info.email) is None

    async def test_provider_failure(
        self, handler, create_oauth_state, oauth_provider, oauth_code_repository, user_repository
    ) -> None:
        state = await create_oauth_state()
        oauth_provider.exchange_error = RuntimeError("Provider unavailable")

        with pytest.raises(OAuthProviderUnavailableError):
            await handler.handle(ProcessOAuthCallbackCommand(provider="google", code="test", state=state))

        assert await oauth_code_repository.getdel_oauth_info(state) is None
        assert await user_repository.get_by_email(oauth_provider.user_info.email) is None

    async def test_email_conflict(
        self, handler, create_user, create_oauth_state, oauth_provider, oauth_account_repository
    ) -> None:
        user = await create_user(email=oauth_provider.user_info.email)
        state = await create_oauth_state()

        with pytest.raises(LinkedAnotherUserOAuthError):
            await handler.handle(ProcessOAuthCallbackCommand(provider="google", code="test", state=state))

        assert await oauth_account_repository.get_by_user_id(user.id) == []

    async def test_account_linked_to_another_user(
        self, handler, create_user, create_oauth_account, create_oauth_state, oauth_account_repository
    ) -> None:
        owner = await create_user()
        other_user = await create_user(email="other@example.com", username="otheruser")
        account = await create_oauth_account(owner.id)
        state = await create_oauth_state(user_id=other_user.id)

        with pytest.raises(LinkedAnotherUserOAuthError):
            await handler.handle(ProcessOAuthCallbackCommand(provider="google", code="test", state=state))

        assert await oauth_account_repository.get_by_user_id(owner.id) == [account]
        assert await oauth_account_repository.get_by_user_id(other_user.id) == []

    @pytest.mark.parametrize(
        ("account_active", "user_active", "error"),
        [
            pytest.param(False, True, OAuthInactiveError, id="inactive-account"),
            pytest.param(True, False, UserInactiveError, id="inactive-user"),
        ],
    )
    async def test_inactive_login(
        self, handler, create_user, create_oauth_account, create_oauth_state, session_repository,
        account_active, user_active, error
    ) -> None:
        user = await create_user(is_active=user_active)
        await create_oauth_account(user.id, is_active=account_active)
        state = await create_oauth_state()

        with pytest.raises(error):
            await handler.handle(ProcessOAuthCallbackCommand(provider="google", code="test", state=state))

        assert await session_repository.get_active_by_user(user.id) == []

    async def test_connect_missing_user(self, handler, create_oauth_state, mock_event_bus) -> None:
        state = await create_oauth_state(user_id=999_999)

        with pytest.raises(NotFoundUserError):
            await handler.handle(ProcessOAuthCallbackCommand(provider="google", code="test", state=state))

        assert mock_event_bus.published_events == []

    async def test_registration_disabled(
        self, handler, create_oauth_state, monkeypatch, mock_event_bus
    ) -> None:
        monkeypatch.setattr(auth_config, "USER_IS_ACTIVE", False)
        state = await create_oauth_state()

        with pytest.raises(UserInactiveError):
            await handler.handle(ProcessOAuthCallbackCommand(provider="google", code="test", state=state))

        assert mock_event_bus.of_type(NewSessionEvent) == []

    async def test_registration_without_default_role(
        self, handler, create_oauth_state, monkeypatch, mock_event_bus
    ) -> None:
        state = await create_oauth_state()
        monkeypatch.setattr(RoleRepository, "get_with_permission_by_name", AsyncMock(return_value=None))

        with pytest.raises(NotFoundRoleError):
            await handler.handle(ProcessOAuthCallbackCommand(provider="google", code="test", state=state))

        assert mock_event_bus.published_events == []

    async def test_login_with_account_of_deleted_user(
        self, handler, create_user, create_oauth_account, create_oauth_state, session_repository
    ) -> None:
        user = await create_user(deleted_at=now_utc())
        await create_oauth_account(user.id)
        state = await create_oauth_state()

        with pytest.raises(NotFoundUserError):
            await handler.handle(ProcessOAuthCallbackCommand(provider="google", code="test", state=state))

        assert await session_repository.get_active_by_user(user.id) == []
