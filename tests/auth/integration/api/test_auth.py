from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from httpx import AsyncClient

from app.auth.config import auth_config
from app.auth.models.oauth import OAuthAccount, OAuthProviderEnum
from tests.support.http import api_path


@pytest.mark.integration
@pytest.mark.auth
@pytest.mark.asyncio
class TestAuthHttpEndpoints:

    async def test_login_refresh_logout(self, client: AsyncClient, create_user) -> None:
        password = "TestPass123!"
        user = await create_user(password=password)
        auth_url = client.base_url.copy_with(scheme="https").join(api_path("auth/"))

        login = await client.post(auth_url.join("login/"), data={"username": user.username, "password": password})

        assert login.status_code == 200
        assert set(login.json()) == {"access_token"}
        assert login.json()["access_token"]
        refresh_token = login.cookies["refresh_token"]

        refresh = await client.post(auth_url.join("refresh/"))

        assert refresh.status_code == 200
        assert refresh.json()["access_token"] != login.json()["access_token"]
        assert refresh.cookies["refresh_token"] != refresh_token

        logout = await client.post(auth_url.join("logout/"))

        assert logout.status_code == 204
        assert logout.content == b""
        assert "refresh_token=" in logout.headers["set-cookie"]
        assert "refresh_token" not in client.cookies

    async def test_login_requires_form_fields(self, client: AsyncClient) -> None:
        response = await client.post(api_path("auth/login/"), data={"username": "testuser"})

        assert response.status_code == 422
        assert response.json()["error"]["code"] == "VALIDATION"

    async def test_refresh_requires_cookie(self, client: AsyncClient) -> None:
        response = await client.post(api_path("auth/refresh/"))

        assert response.status_code == 403
        assert response.json()["error"]["code"] == "INVALID_TOKEN"

    async def test_verify_email(self, client: AsyncClient, create_user, mock_mail_service, db_session) -> None:
        user = await create_user()

        send = await client.post(api_path("auth/verifications/email/"), json={"email": user.email})

        assert send.status_code == 204
        assert send.content == b""
        mail, = mock_mail_service.sent_emails
        assert mail["data"].recipient == user.email

        verify = await client.post(
            api_path("auth/verifications/email/verify/"),
            json={"token": mail["template"].token},
        )

        assert verify.status_code == 204
        assert verify.content == b""
        await db_session.refresh(user)
        assert user.is_verified

    async def test_reset_password(
        self, client: AsyncClient, create_user, mock_mail_service, hash_service, db_session
    ) -> None:
        user = await create_user()
        password = "ResetPass123!"

        send = await client.post(api_path("auth/password/send_reset/"), json={"email": user.email})

        assert send.status_code == 204
        assert send.content == b""
        mail, = mock_mail_service.sent_emails
        assert mail["data"].recipient == user.email

        reset = await client.post(
            api_path("auth/password/reset/"),
            json={"token": mail["template"].token, "password": password, "password_repeat": password},
        )

        assert reset.status_code == 204
        assert reset.content == b""
        await db_session.refresh(user)
        assert await hash_service.verify_password(password, user.password_hash)

    async def test_change_password(
        self, client: AsyncClient, get_user_jwt_data, create_auth_headers, hash_service, db_session
    ) -> None:
        old_password = "BeforePass123!"
        new_password = "AfterPass123!"
        user, user_jwt_data = await get_user_jwt_data(password=old_password)

        response = await client.post(
            api_path("auth/password/change/"),
            headers=create_auth_headers(user_jwt_data),
            json={"old_password": old_password, "password": new_password, "password_repeat": new_password},
        )

        assert response.status_code == 204
        assert response.content == b""
        await db_session.refresh(user)
        assert await hash_service.verify_password(new_password, user.password_hash)

    @pytest.mark.parametrize("connect", [False, True], ids=["sign-in", "connect"])
    async def test_oauth(
        self, client: AsyncClient, get_user_jwt_data, create_auth_headers, monkeypatch, connect
    ) -> None:
        monkeypatch.setattr(auth_config, "USER_IS_ACTIVE", True)
        headers = {}
        authorize_path = "auth/oauth/google/authorize/"
        if connect:
            _, user_jwt_data = await get_user_jwt_data()
            headers = create_auth_headers(user_jwt_data)
            authorize_path += "connect/"

        authorize = await client.post(
            api_path(authorize_path),
            headers=headers,
            json={"device_id": str(uuid4()), "platform": "web", "device_name": "Test browser"},
        )

        assert authorize.status_code == 200
        query = parse_qs(urlsplit(authorize.json()["url"]).query)
        assert query["code_challenge_method"] == ["S256"]

        callback = await client.get(
            api_path("auth/oauth/google/callback/"),
            params={"state": query["state"][0], "code": "test-code"},
        )

        assert callback.status_code == 200
        assert callback.cookies["refresh_token"]
        accounts = await client.get(
            api_path("auth/oauth/"),
            headers={"Authorization": f"Bearer {callback.json()['access_token']}"},
        )

        assert accounts.status_code == 200
        account, = accounts.json()
        assert account["provider"] == "google"
        assert account["provider_user_id"] == "ext-1"
        assert account["is_active"] is True

    async def test_oauth_list_only_returns_own_accounts(
        self, client: AsyncClient, get_user_jwt_data, create_auth_headers, db_session
    ) -> None:
        owner, owner_jwt = await get_user_jwt_data()
        _, other_jwt = await get_user_jwt_data(email="other@example.com", username="otheruser")
        db_session.add(
            OAuthAccount(
                provider=OAuthProviderEnum.GITHUB,
                provider_user_id="12345",
                provider_email=owner.email,
                user_id=owner.id,
            )
        )
        await db_session.commit()

        own = await client.get(api_path("auth/oauth/"), headers=create_auth_headers(owner_jwt))
        other = await client.get(api_path("auth/oauth/"), headers=create_auth_headers(other_jwt))

        assert own.status_code == 200
        account, = own.json()
        assert account["provider_user_id"] == "12345"
        assert account["user_id"] == owner.id
        assert other.status_code == 200
        assert other.json() == []
