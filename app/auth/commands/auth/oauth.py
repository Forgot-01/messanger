import logging
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dtos.tokens import TokenGroup
from app.auth.dtos.user import AuthUserJWTData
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
from app.auth.models.role_permission import RolesEnum
from app.auth.models.user import User
from app.auth.repositories.oauth import OauthAccountRepository, OAuthCodeRepository
from app.auth.repositories.role import RoleRepository
from app.auth.repositories.user import UserRepository
from app.auth.services.jwt import AuthJWTManager
from app.auth.services.oauth_manager import OAuthManager
from app.auth.services.session import DeviceSessionManager
from app.auth.services.username import UsernameGenerator
from app.core.commands import BaseCommand, BaseCommandHandler
from app.core.events.service import BaseEventBus

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ProcessOAuthCallbackCommand(BaseCommand):
    provider: str
    code: str | None
    state: str


@dataclass(frozen=True)
class ProcessOAuthCallbackCommandHandler(BaseCommandHandler[ProcessOAuthCallbackCommand, TokenGroup]):
    session: AsyncSession
    jwt_manager: AuthJWTManager
    oauth_manager: OAuthManager
    user_repository: UserRepository
    role_repository: RoleRepository
    session_manager: DeviceSessionManager
    oauth_repository: OauthAccountRepository
    oauth_code_repository: OAuthCodeRepository
    username_generator: UsernameGenerator
    event_bus: BaseEventBus

    async def handle(self, command: ProcessOAuthCallbackCommand) -> TokenGroup:
            if command.code is None:
                raise OAuthProviderUnavailableError(provider=command.provider)

            oauth_info = await self.oauth_code_repository.getdel_oauth_info(command.state)
            if oauth_info is None:
                raise OAuthStateNotFoundError(state=command.state)

            if oauth_info.provider != command.provider:
                raise InvalidOAuthProviderError

            user_id = oauth_info.user_id or 0

            oauth_data = await self.oauth_manager.process_callback(
                command.provider,
                command.code,
                code_verifier=oauth_info.code_verifier,
            )

            oauth_account = await self.oauth_repository.get_by_provider_and_user_id(
                provider=OAuthProviderEnum(command.provider), provider_user_id=oauth_data.provider_user_id
            )

            if user_id != 0:
                if oauth_account and oauth_account.user_id != user_id:
                    raise LinkedAnotherUserOAuthError(provider=command.provider)

                if not oauth_account:
                    oauth_account = OAuthAccount(
                        provider=OAuthProviderEnum(command.provider),
                        provider_email=oauth_data.email,
                        provider_user_id=oauth_data.provider_user_id,
                        user_id=user_id
                    )
                    await self.oauth_repository.create(oauth_account)

                user = await self.user_repository.get_user_with_permission_by_id(user_id)
                if not user:
                    raise NotFoundUserError(user_by=user_id, user_field="id")

            elif oauth_account:
                if oauth_account.is_active is False:
                    raise OAuthInactiveError

                user = await self.user_repository.get_user_with_permission_by_id(oauth_account.user_id)

                if not user:
                    raise NotFoundUserError(user_by=user_id, user_field="id")

                user_id = oauth_account.user_id

            else:
                role = await self.role_repository.get_with_permission_by_name(
                    RolesEnum.STANDARD_USER.value.name
                )
                if not role:
                    raise NotFoundRoleError(name=RolesEnum.STANDARD_USER.value.name)

                user = await self.user_repository.get_by_email(oauth_data.email)
                if user:
                    raise LinkedAnotherUserOAuthError(provider=command.provider)

                user = User.create_oauth(
                    email=oauth_data.email,
                    username=await self.username_generator.generate(
                        preferred=oauth_data.username, email=oauth_data.email
                    ),
                    roles={role }
                )
                await self.user_repository.create(user)
                await self.session.flush()
                user.verify()
                await self.event_bus.publish(user.pull_events())

                user_id = user.id
                oauth_account = OAuthAccount(
                    provider=OAuthProviderEnum(command.provider),
                    provider_email=oauth_data.email,
                    provider_user_id=oauth_data.provider_user_id,
                    user_id=user_id
                )
                await self.oauth_repository.create(oauth_account)

            if not user.can_login():
                raise UserInactiveError

            device, session = await self.session_manager.get_or_create_session(
                user_id=user_id, did=oauth_info.device.device_id, device_name=oauth_info.device.device_name,
                platform=oauth_info.device.platform, os_version=oauth_info.device.os_version,
                app_version=oauth_info.device.app_version, fcm_token=oauth_info.device.fcm_token,
                ip_address=oauth_info.ip_address, user_agent=oauth_info.user_agent
            )
            await self.event_bus.publish(session.pull_events())
            await self.session.commit()

            token_group = self.jwt_manager.create_token_pair(
                AuthUserJWTData.create_from_user(user, device_id=str(device.id), session_id=str(session.id))
            )

            logger.info(
                "OAuth Callback",
                extra={
                    "provider": command.provider,
                    "oauth_id": oauth_account.id,
                    "user_id": user_id
                }
            )

            return token_group
