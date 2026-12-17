from dataclasses import replace
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest

from app.auth.commands.auth.auth_url import CreateOAuthAuthorizeUrlCommand, CreateOAuthAuthorizeUrlCommandHandler
from app.auth.repositories.oauth import OauthAccountRepository
from app.auth.services.oauth_manager import OAuthProviderFactory
from tests.mocks import FakeOAuthProvider


@pytest.fixture
async def oauth_provider(di_container) -> FakeOAuthProvider:
    factory = await di_container.get(OAuthProviderFactory)
    provider = factory.get_provider("google")
    assert isinstance(provider, FakeOAuthProvider)
    return provider


@pytest.fixture
async def oauth_account_repository(request_container) -> OauthAccountRepository:
    return await request_container.get(OauthAccountRepository)


@pytest.fixture
def oauth_authorize_command() -> CreateOAuthAuthorizeUrlCommand:
    return CreateOAuthAuthorizeUrlCommand(
        provider="google",
        user_id=None,
        device_id=str(uuid4()),
        platform="web",
        device_name="Test browser",
        os_version="24.04",
        app_version="1.0",
        fcm_token=None,
        ip_address="127.0.0.1",
        user_agent="Test browser",
    )


@pytest.fixture
async def create_oauth_state(request_container, oauth_authorize_command):
    handler = await request_container.get(CreateOAuthAuthorizeUrlCommandHandler)

    async def create(user_id: int | None = None) -> str:
        url = await handler.handle(replace(oauth_authorize_command, user_id=user_id))
        return parse_qs(urlsplit(url).query)["state"][0]

    return create
