import pytest
from dishka import AsyncContainer

from app.auth.commands.users.reset_password import ResetPasswordCommand, ResetPasswordCommandHandler
from app.auth.commands.users.send_reset_password import SendResetPasswordCommand, SendResetPasswordCommandHandler


@pytest.mark.integration
@pytest.mark.auth
@pytest.mark.asyncio
class TestSendResetPasswordCommand:

    @pytest.fixture
    async def handler(
        self,
        request_container: AsyncContainer
    ) -> SendResetPasswordCommandHandler:
        return await request_container.get(SendResetPasswordCommandHandler)

    async def test_success_send_reset_password(
        self,
        handler,
        create_user,
        mock_mail_service,
        request_container,
        hash_service,
        db_session,
    ) -> None:
        user = await create_user(email="test@gmail.com")

        await handler.handle(SendResetPasswordCommand(
            email=user.email
        ))

        assert len(mock_mail_service.sent_emails) == 1
        mail = mock_mail_service.sent_emails[0]
        assert mail["data"].recipient == user.email
        template = mail["template"]

        command_handler = await request_container.get(ResetPasswordCommandHandler)
        await command_handler.handle(
            ResetPasswordCommand(
                token=template.token,
                password="NewPass123!",
                password_repeat="NewPass123!",
            )
        )

        await db_session.refresh(user)
        assert await hash_service.verify_password("NewPass123!", user.password_hash)

    async def test_send_reset_password_to_unknown_email(self, handler, mock_mail_service, redis_client) -> None:
        await handler.handle(SendResetPasswordCommand(email="missing@example.com"))

        assert mock_mail_service.sent_emails == []
        assert await redis_client.keys("reset_password:*") == []
