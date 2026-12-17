import hashlib
from datetime import timedelta

import pytest
from dishka import AsyncContainer

from app.auth.commands.users.reset_password import ResetPasswordCommand, ResetPasswordCommandHandler
from app.auth.exceptions import NotFoundUserError, PasswordMismatchError
from app.core.services.auth.exceptions import InvalidTokenError
from app.core.utils import fromtimestamp


@pytest.mark.integration
@pytest.mark.auth
@pytest.mark.asyncio
class TestResetPasswordCommand:

    @pytest.fixture
    async def handler(
        self,
        request_container: AsyncContainer
    ) -> ResetPasswordCommandHandler:
        return await request_container.get(ResetPasswordCommandHandler)

    @pytest.fixture
    async def get_reset_password_code(
        self,
        token_blacklist_repository,
        create_user,
    ) -> tuple[str, int]:
        user = await create_user()

        verify_code = "0001"
        hashed_token = hashlib.sha256(verify_code.encode()).hexdigest()
        await token_blacklist_repository.add_code(
            hashed_token,
            user_id=user.id,
            expiration=timedelta(minutes=1),
            type_code="reset_password"
        )
        return verify_code, user.id

    async def test_reset_password_success(
        self, handler, get_reset_password_code, user_repository, hash_service,
        token_blacklist_repository,
    ) -> None:
        reset_code, user_id = get_reset_password_code

        await handler.handle(
            ResetPasswordCommand(
                token=reset_code,
                password="NewPass1234!",
                password_repeat="NewPass1234!",
            )
        )

        user = await user_repository.get_by_id(user_id)
        assert user
        assert await hash_service.verify_password("NewPass1234!", user.password_hash)
        assert await token_blacklist_repository.get_user_blacklist(user_id) != fromtimestamp(float("0"))

        with pytest.raises(InvalidTokenError):
            await handler.handle(
                ResetPasswordCommand(
                    token=reset_code,
                    password="NewPass1234!",
                    password_repeat="NewPass1234!",
                )
            )

    async def test_reset_password_mismatch(
        self, handler, get_reset_password_code, token_blacklist_repository, user_repository, hash_service
    ) -> None:
        reset_code, user_id = get_reset_password_code

        with pytest.raises(PasswordMismatchError):
            await handler.handle(
                ResetPasswordCommand(
                    token=reset_code,
                    password="NewPass1234!",
                    password_repeat="PasswordMismatch1234!",
                )
            )

        assert await token_blacklist_repository.get_user_blacklist(user_id) == fromtimestamp(float("0"))
        user = await user_repository.get_by_id(user_id)
        assert user is not None
        assert await hash_service.verify_password("TestPass123!", user.password_hash)
        with pytest.raises(InvalidTokenError):
            await handler.handle(
                ResetPasswordCommand(
                    token=reset_code,
                    password="NewPass1234!",
                    password_repeat="NewPass1234!",
                )
            )

    @pytest.mark.parametrize("code_status", ["unknown", "expired", "wrong_type"])
    async def test_invalid_code(
        self, handler, get_reset_password_code, token_blacklist_repository, redis_client, user_repository, hash_service,
        code_status
    ) -> None:
        code, user_id = get_reset_password_code
        hashed_code = hashlib.sha256(code.encode()).hexdigest()

        if code_status == "unknown":
            code = "unknown-code"
        elif code_status == "expired":
            assert await redis_client.pexpire(f"reset_password:{hashed_code}", 0)
        else:
            assert await redis_client.delete(f"reset_password:{hashed_code}") == 1
            await token_blacklist_repository.add_code(
                hashed_code, user_id=user_id, expiration=timedelta(minutes=1), type_code="verify"
            )

        with pytest.raises(InvalidTokenError):
            await handler.handle(
                ResetPasswordCommand(
                    token=code,
                    password="NewPass1234!",
                    password_repeat="NewPass1234!",
                )
            )

        user = await user_repository.get_by_id(user_id)
        assert user is not None
        assert await hash_service.verify_password("TestPass123!", user.password_hash)
        assert await token_blacklist_repository.get_user_blacklist(user_id) == fromtimestamp(0)

    async def test_code_for_missing_user(
        self, handler, token_blacklist_repository, mock_event_bus
    ) -> None:
        code = "0001"
        hashed_code = hashlib.sha256(code.encode()).hexdigest()
        await token_blacklist_repository.add_code(
            hashed_code, user_id=0, expiration=timedelta(minutes=1), type_code="reset_password"
        )

        with pytest.raises(NotFoundUserError):
            await handler.handle(
                ResetPasswordCommand(
                    token=code,
                    password="NewPass1234!",
                    password_repeat="NewPass1234!",
                )
            )

        assert mock_event_bus.published_events == []
        assert await token_blacklist_repository.is_valid_code(hashed_code, type_code="reset_password") is None
