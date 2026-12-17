import base64
import hashlib
from dataclasses import replace
from urllib.parse import parse_qs, urlsplit

import pytest
from dishka import AsyncContainer

from app.auth.commands.auth.auth_url import CreateOAuthAuthorizeUrlCommandHandler
from app.auth.dtos.device import DeviceInfo
from app.auth.exceptions import NotExistProviderOAuthError


@pytest.mark.integration
@pytest.mark.auth
@pytest.mark.asyncio
class TestCreateOAuthAuthorizeUrlCommand:

    @pytest.fixture
    async def handler(
        self,
        request_container: AsyncContainer
    ) -> CreateOAuthAuthorizeUrlCommandHandler:
        return await request_container.get(CreateOAuthAuthorizeUrlCommandHandler)

    @pytest.mark.parametrize("connect", [False, True], ids=["sign-in", "connect"])
    async def test_create_url(
        self, handler, oauth_authorize_command, oauth_code_repository, oauth_provider,
        create_user, redis_client, connect
    ) -> None:
        user_id = (await create_user()).id if connect else None
        command = replace(oauth_authorize_command, user_id=user_id)

        url = await handler.handle(command)
        parts = urlsplit(url)
        params = parse_qs(parts.query)
        state = params["state"][0]

        assert url.split("?")[0] == oauth_provider.base_auth_url
        assert params["client_id"] == [oauth_provider.client_id]
        assert params["code_challenge_method"] == ["S256"]
        assert 0 < await redis_client.ttl(f"oauth:state:{state}") <= 600

        info = await oauth_code_repository.getdel_oauth_info(state)
        assert info is not None
        assert info.user_id == user_id
        assert info.provider == command.provider
        assert info.device == DeviceInfo.model_validate(command)
        assert info.ip_address == command.ip_address
        assert info.user_agent == command.user_agent
        digest = hashlib.sha256(info.code_verifier.encode("ascii")).digest()
        expected_challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
        assert params["code_challenge"] == [expected_challenge]

        second_url = await handler.handle(command)
        assert parse_qs(urlsplit(second_url).query)["state"] != [state]

    async def test_unknown_provider(self, handler, oauth_authorize_command, oauth_provider) -> None:
        with pytest.raises(NotExistProviderOAuthError):
            await handler.handle(replace(oauth_authorize_command, provider="unknown"))

        assert oauth_provider.exchanged_codes == []
