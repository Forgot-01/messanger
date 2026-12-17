from datetime import timedelta

import pytest
from httpx import AsyncClient, QueryParams

from app.auth.models.oauth import OAuthAccount, OAuthProviderEnum
from app.core.utils import now_utc
from tests.support.http import api_path


@pytest.mark.integration
@pytest.mark.auth
@pytest.mark.asyncio
class TestUserHttpEndpoints:

    async def test_register(self, client: AsyncClient, user_repository) -> None:
        password = "RegisterPass123!"
        response = await client.post(
            api_path("users/register/"),
            json={
                "email": "newuser@example.com",
                "username": "newuser",
                "password": password,
                "password_repeat": password,
            },
        )

        assert response.status_code == 201
        user = await user_repository.get_by_email("newuser@example.com")
        assert user is not None
        assert response.json() == {"id": user.id, "username": "newuser", "email": "newuser@example.com"}

    async def test_me(self, client: AsyncClient, get_user_jwt_data, create_auth_headers) -> None:
        user, user_jwt_data = await get_user_jwt_data()

        response = await client.get(api_path("users/me/"), headers=create_auth_headers(user_jwt_data))

        assert response.status_code == 200
        assert response.json() == {"id": user.id, "username": user.username, "email": user.email}

    async def test_me_requires_authentication(self, client: AsyncClient) -> None:
        response = await client.get(api_path("users/me/"))

        assert response.status_code == 401
        assert response.json()["error"]["code"] == "NOT_AUTHENTICATED"

    async def test_me_for_missing_user(
        self, client: AsyncClient, make_user_jwt, create_auth_headers
    ) -> None:
        headers = create_auth_headers(make_user_jwt(id="0"))

        response = await client.get(api_path("users/me/"), headers=headers)

        assert response.status_code == 404

    @pytest.mark.parametrize(
        ("username", "available", "reason"),
        [
            ("newusername", True, None),
            ("TAKENNAME", False, "taken"),
            ("admin", False, "reserved"),
        ],
    )
    async def test_check_username(
        self, client: AsyncClient, create_user, get_user_jwt_data, create_auth_headers,
        username, available, reason
    ) -> None:
        _, user_jwt_data = await get_user_jwt_data()
        await create_user(username="takenname", email="taken@example.com")

        response = await client.get(
            api_path("users/username/check/"),
            headers=create_auth_headers(user_jwt_data),
            params={"username": username},
        )

        assert response.status_code == 200
        assert response.json() == {"username": username, "available": available, "reason": reason}

    async def test_change_username(self, client: AsyncClient, get_user_jwt_data, create_auth_headers) -> None:
        user, user_jwt_data = await get_user_jwt_data()

        response = await client.put(
            api_path("users/me/username/"),
            headers=create_auth_headers(user_jwt_data),
            json={"username": "updateduser"},
        )

        assert response.status_code == 200
        assert response.json() == {"id": user.id, "username": "updateduser", "email": user.email}

    async def test_delete_own_account(
        self, client: AsyncClient, get_user_jwt_data, create_auth_headers, user_repository
    ) -> None:
        user, user_jwt_data = await get_user_jwt_data()

        response = await client.delete(api_path(f"users/{user.id}/"), headers=create_auth_headers(user_jwt_data))

        assert response.status_code == 204
        assert response.content == b""
        assert await user_repository.get_by_id(user.id) is None

    async def test_assign_and_remove_role(
        self, client: AsyncClient, create_user, create_role, admin_headers, db_session
    ) -> None:
        user = await create_user()
        role = await create_role()

        assign = await client.post(
            api_path(f"users/{user.id}/roles/"),
            headers=admin_headers,
            json={"role_name": role.name},
        )

        assert assign.status_code == 200
        await db_session.refresh(user, attribute_names=["roles"])
        assert role in user.roles

        remove = await client.delete(api_path(f"users/{user.id}/roles/{role.name}/"), headers=admin_headers)

        assert remove.status_code == 204
        assert remove.content == b""
        await db_session.refresh(user, attribute_names=["roles"])
        assert role not in user.roles

    async def test_add_and_remove_permissions(self, client: AsyncClient, create_user, admin_headers, db_session) -> None:
        user = await create_user()
        url = api_path(f"users/{user.id}/permissions/")
        body = {"permissions": ["user:view"]}

        add = await client.post(url, headers=admin_headers, json=body)

        assert add.status_code == 200
        await db_session.refresh(user, attribute_names=["permissions"])
        assert {permission.name for permission in user.permissions} == {"user:view"}

        remove = await client.request("DELETE", url, headers=admin_headers, json=body)

        assert remove.status_code == 204
        assert remove.content == b""
        await db_session.refresh(user, attribute_names=["permissions"])
        assert not user.permissions

    async def test_list_active_own_sessions(
        self, client: AsyncClient, get_user_and_token_group, session_repository, db_session
    ) -> None:
        user, tokens = await get_user_and_token_group()
        await get_user_and_token_group(email="other@example.com", username="otheruser")
        headers = {"Authorization": f"Bearer {tokens.access_token}"}

        response = await client.get(api_path("users/sessions/"), headers=headers)

        assert response.status_code == 200
        item, = response.json()
        assert item["user_id"] == user.id
        assert item["revoked_at"] is None

        session, = await session_repository.get_active_by_user(user.id)
        assert item["id"] == str(session.id)
        session.deactivate()
        await db_session.commit()

        response = await client.get(api_path("users/sessions/"), headers=headers)

        assert response.status_code == 200
        assert response.json() == []

    async def test_list_users(self, client: AsyncClient, admin_headers, create_user) -> None:
        await create_user(email="alpha@example.com", username="api_alpha", is_verified=True)
        beta = await create_user(email="beta@example.com", username="api_beta", is_verified=True)
        await create_user(email="unverified@example.com", username="api_unverified")
        await create_user(email="inactive@example.com", username="api_inactive", is_verified=True, is_active=False)
        await create_user(email="different@example.org", username="api_different", is_verified=True)

        response = await client.get(
            api_path("users/"),
            headers=admin_headers,
            params={
                "email": "@example.com",
                "username": "API_",
                "is_active": "true",
                "is_verified": "true",
                "sort": "username:asc",
                "page": 2,
                "page_size": 1,
            },
        )

        assert response.status_code == 200
        page = response.json()
        assert (page["total"], page["page"], page["page_size"]) == (2, 2, 1)
        user, = page["items"]
        assert user["id"] == beta.id
        assert user["username"] == beta.username
        assert user["is_active"] is True
        assert user["is_verified"] is True

    async def test_filter_users_by_roles_and_permissions(
        self, client: AsyncClient, admin_headers, create_user, create_role, db_session
    ) -> None:
        role = await create_role()
        permissions = {"user:view", "role:view"}
        match = await create_user(email="match@example.com", username="api_match", permission_names=permissions)
        await create_user(email="wrongrole@example.com", username="api_wrongrole", permission_names=permissions)
        wrong_permission = await create_user(email="wrongperm@example.com", username="api_wrongperm")
        match.add_role(role)
        wrong_permission.add_role(role)
        await db_session.commit()

        response = await client.get(
            api_path("users/"),
            headers=admin_headers,
            params=QueryParams({"role_names": [role.name, "user"], "permission_names": sorted(permissions)}),
        )

        assert response.status_code == 200
        assert response.json()["total"] == 1
        user, = response.json()["items"]
        assert user["id"] == match.id
        assert {role["name"] for role in user["roles"]} == {"test_role", "user"}
        assert {permission["name"] for permission in user["permissions"]} == permissions

    @pytest.mark.parametrize("is_deleted", [True, False], ids=["deleted", "active"])
    async def test_filter_users_by_deletion(
        self, client: AsyncClient, admin_headers, create_user, is_deleted
    ) -> None:
        active = await create_user(email="active@example.com", username="api_active")
        deleted = await create_user(email="deleted@example.com", username="api_deleted", deleted_at=now_utc())
        expected = deleted if is_deleted else active

        response = await client.get(
            api_path("users/"),
            headers=admin_headers,
            params={"username": "api_", "is_deleted": str(is_deleted).lower()},
        )

        assert response.status_code == 200
        assert response.json()["total"] == 1
        assert [user["id"] for user in response.json()["items"]] == [expected.id]

    @pytest.mark.parametrize("has_accounts", [True, False], ids=["with-relations", "without-relations"])
    async def test_filter_users_by_related_records(
        self, client: AsyncClient, admin_headers, create_user, get_user_and_token_group, db_session, has_accounts
    ) -> None:
        linked, _ = await get_user_and_token_group(email="linked@example.com", username="api_linked")
        unlinked = await create_user(email="unlinked@example.com", username="api_unlinked")
        oauth_only = await create_user(email="oauthonly@example.com", username="api_oauth")
        await get_user_and_token_group(email="sessiononly@example.com", username="api_session")
        db_session.add_all([
            OAuthAccount(
                provider=OAuthProviderEnum.GOOGLE,
                provider_user_id=user.username,
                provider_email=user.email,
                user_id=user.id,
            )
            for user in (linked, oauth_only)
        ])
        await db_session.commit()
        value = str(has_accounts).lower()

        response = await client.get(
            api_path("users/"),
            headers=admin_headers,
            params={"username": "api_", "has_oauth_accounts": value, "has_sessions": value},
        )

        assert response.status_code == 200
        assert response.json()["total"] == 1
        user, = response.json()["items"]
        assert user["id"] == (linked.id if has_accounts else unlinked.id)

    async def test_filter_users_by_dates(self, client: AsyncClient, admin_headers, create_user, db_session) -> None:
        inside = await create_user(email="inside@example.com", username="api_inside")
        today = now_utc()
        inside.created_at = today
        inside.updated_at = today
        for field in ("created_at", "updated_at"):
            for days in (-2, 2):
                suffix = f"{field[0]}{days + 2}"
                user = await create_user(email=f"{suffix}@example.com", username=f"api_{suffix}")
                user.created_at = today
                user.updated_at = today
                setattr(user, field, today + timedelta(days=days))
        await db_session.commit()

        response = await client.get(
            api_path("users/"),
            headers=admin_headers,
            params={
                "username": "api_",
                "created_after": (today - timedelta(days=1)).isoformat(),
                "created_before": (today + timedelta(days=1)).isoformat(),
                "updated_after": (today - timedelta(days=1)).isoformat(),
                "updated_before": (today + timedelta(days=1)).isoformat(),
            },
        )

        assert response.status_code == 200
        assert response.json()["total"] == 1
        assert [user["id"] for user in response.json()["items"]] == [inside.id]

    async def test_list_requires_permission(
        self, client: AsyncClient, create_auth_headers, user_jwt
    ) -> None:
        response = await client.get(api_path("users/"), headers=create_auth_headers(user_jwt))

        assert response.status_code == 403
        assert response.json()["error"]["code"] == "ACCESS_DENIED"
        assert response.json()["error"]["detail"]["permissions"] == ["user:view"]

    async def test_list_validates_pagination(self, client: AsyncClient, admin_headers) -> None:
        response = await client.get(api_path("users/"), headers=admin_headers, params={"page": 0, "page_size": 101})

        assert response.status_code == 422
        assert response.json()["error"]["code"] == "VALIDATION"
        errors = response.json()["error"]["detail"]
        assert {error["loc"][-1] for error in errors} == {"page", "page_size"}
