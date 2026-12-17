import hashlib
from datetime import timedelta

import pytest
from dishka import AsyncContainer

from app.auth.commands.users.verify import VerifyCommand, VerifyCommandHandler
from app.auth.exceptions import NotFoundUserError
from app.core.services.auth.exceptions import InvalidTokenError


@pytest.mark.integration
@pytest.mark.auth
@pytest.mark.asyncio
class TestVerifyCommand:

    @pytest.fixture
    async def handler(
        self,
        request_container: AsyncContainer
    ) -> VerifyCommandHandler:
        return await request_container.get(VerifyCommandHandler)

    @pytest.fixture
    async def get_verify_code(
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
            expiration=timedelta(minutes=1)
        )
        return verify_code, user.id

    async def test_verify_success(
        self, handler, get_verify_code, user_repository
    ) -> None:
        verify_code, user_id = get_verify_code

        await handler.handle(
            VerifyCommand(
                token=verify_code
            )
        )

        user = await user_repository.get_by_id(user_id)
        assert user
        assert user.is_verified

        with pytest.raises(InvalidTokenError):
            await handler.handle(
                VerifyCommand(
                    token=verify_code
                )
            )

    @pytest.mark.parametrize("code_status", ["unknown", "expired", "wrong_type"])
    async def test_invalid_code(
        self, handler, get_verify_code, token_blacklist_repository, redis_client, user_repository,
        code_status
    ) -> None:
        code, user_id = get_verify_code
        hashed_code = hashlib.sha256(code.encode()).hexdigest()
        if code_status == "unknown":
            code = "unknown-code"

        elif code_status == "expired":
            assert await redis_client.pexpire(f"verify:{hashed_code}", 0)

        else:
            assert await redis_client.delete(f"verify:{hashed_code}") == 1
            await token_blacklist_repository.add_code(
                hashed_code, user_id=user_id, expiration=timedelta(minutes=1), type_code="reset_password"
            )

        with pytest.raises(InvalidTokenError):
            await handler.handle(
                VerifyCommand(token=code)
            )

        user = await user_repository.get_by_id(user_id)
        assert user is not None
        assert not user.is_verified

    async def test_code_for_missing_user(
        self, handler, token_blacklist_repository, mock_event_bus
    ) -> None:
        code = "0001"
        hashed_code = hashlib.sha256(code.encode()).hexdigest()

        await token_blacklist_repository.add_code(
            hashed_code, user_id=0, expiration=timedelta(minutes=1), type_code="verify"
        )

        with pytest.raises(NotFoundUserError):
            await handler.handle(
                VerifyCommand(token=code)
            )

        assert mock_event_bus.published_events == []
        assert await token_blacklist_repository.is_valid_code(hashed_code, type_code="verify") is None
