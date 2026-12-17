import pytest
from dishka import AsyncContainer

from app.auth.commands.users.send_verify import SendVerifyCommand, SendVerifyCommandHandler
from app.auth.commands.users.verify import VerifyCommand, VerifyCommandHandler
from app.auth.emails.templates import VerifyTokenTemplate
from app.auth.models.user import VerifiedUserEvent


@pytest.mark.integration
@pytest.mark.auth
@pytest.mark.asyncio
class TestSendVerifyCommand:

    @pytest.fixture
    async def handler(
        self,
        request_container: AsyncContainer
    ) -> SendVerifyCommandHandler:
        return await request_container.get(SendVerifyCommandHandler)


    async def test_send_verify(
        self,
        handler,
        create_user,
        mock_mail_service,
        request_container,
        mock_event_bus,
        db_session,
    ) -> None:
        user = await create_user(email="test@gmail.com")

        await handler.handle(SendVerifyCommand(
            email=user.email
        ))

        assert len(mock_mail_service.sent_emails) == 1
        mail = mock_mail_service.sent_emails[0]
        assert mail["data"].recipient == user.email
        template = mail["template"]
        assert isinstance(template, VerifyTokenTemplate)
        assert template.email == user.email

        command_handler = await request_container.get(VerifyCommandHandler)
        await command_handler.handle(
            VerifyCommand(
                token=template.token,
            )
        )

        await db_session.refresh(user)
        assert user.is_verified
        assert mock_event_bus.one_of_type(VerifiedUserEvent).user_id == user.id

    async def test_send_verify_fake_email(
        self,
        handler,
        mock_mail_service,
        redis_client,
    ) -> None:
        await handler.handle(SendVerifyCommand(
            email="fake@gmail.com"
        ))
        await handler.handle(SendVerifyCommand(
            email="fake1@gmail.com"
        ))

        assert mock_mail_service.sent_emails == []
        assert await redis_client.keys("verify:*") == []

