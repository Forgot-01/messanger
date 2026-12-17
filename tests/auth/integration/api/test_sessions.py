from datetime import timedelta
from uuid import UUID

import pytest
from httpx import AsyncClient

from app.core.utils import now_utc
from tests.support.http import api_path


@pytest.mark.integration
@pytest.mark.auth
@pytest.mark.asyncio
class TestSessionsHttpEndpoints:

    async def test_deactivate_own_session(
        self, client: AsyncClient, get_user_and_token_group, session_repository, db_session
    ) -> None:
        user, tokens = await get_user_and_token_group()
        session, = await session_repository.get_active_by_user(user.id)
        headers = {"Authorization": f"Bearer {tokens.access_token}"}

        response = await client.delete(api_path(f"sessions/{session.id}/"), headers=headers)

        assert response.status_code == 204
        assert response.content == b""
        await db_session.refresh(session)
        assert session.revoked_at is not None

    async def test_filter_sessions(
        self, client: AsyncClient, admin_headers, get_user_and_token_group, session_manager,
        session_repository, auth_jwt_manager, db_session
    ) -> None:
        owner, tokens = await get_user_and_token_group(email="owner@example.com", username="api_owner")
        other, _ = await get_user_and_token_group(email="other@example.com", username="api_other")
        other_session, = await session_repository.get_active_by_user(other.id)
        token = await auth_jwt_manager.validate_token(tokens.access_token)
        first = await session_repository.get_by_id(UUID(token.sid))
        assert first is not None
        _, second = await session_manager.get_or_create_session(
            user_id=owner.id, did="api-second-device", device_name="Second device", platform="web",
            os_version=None, app_version=None, fcm_token=None, ip_address="127.0.0.1", user_agent="Test browser",
        )
        now = now_utc()
        first.last_activity = now - timedelta(minutes=10)
        second.last_activity = now
        other_session.last_activity = now + timedelta(minutes=10)
        await db_session.commit()

        response = await client.get(
            api_path("sessions/"),
            headers=admin_headers,
            params={"user_id": owner.id, "sort": "last_activity:desc", "page": 2, "page_size": 1},
        )

        assert response.status_code == 200
        page = response.json()
        assert (page["total"], page["page"], page["page_size"]) == (2, 2, 1)
        assert [session["id"] for session in page["items"]] == [str(first.id)]

        by_device = await client.get(
            api_path("sessions/"), headers=admin_headers, params={"device_id": str(second.device_id)},
        )

        assert by_device.status_code == 200
        assert by_device.json()["total"] == 1
        assert [session["id"] for session in by_device.json()["items"]] == [str(second.id)]

        by_date = await client.get(
            api_path("sessions/"),
            headers=admin_headers,
            params={
                "last_activity_after": (now - timedelta(minutes=1)).isoformat(),
                "last_activity_before": (now + timedelta(minutes=1)).isoformat(),
            },
        )

        assert by_date.status_code == 200
        assert by_date.json()["total"] == 1
        assert [session["id"] for session in by_date.json()["items"]] == [str(second.id)]

    @pytest.mark.parametrize("is_active", [True, False], ids=["active", "revoked"])
    async def test_filter_sessions_by_activity(
        self, client: AsyncClient, admin_headers, get_user_and_token_group, session_repository, db_session, is_active
    ) -> None:
        active_owner, _ = await get_user_and_token_group(email="active@example.com", username="api_active")
        revoked_owner, _ = await get_user_and_token_group(email="revoked@example.com", username="api_revoked")
        active, = await session_repository.get_active_by_user(active_owner.id)
        revoked, = await session_repository.get_active_by_user(revoked_owner.id)
        revoked.deactivate()
        await db_session.commit()
        expected = active if is_active else revoked

        response = await client.get(
            api_path("sessions/"), headers=admin_headers, params={"is_active": str(is_active).lower()},
        )

        assert response.status_code == 200
        assert response.json()["total"] == 1
        assert [session["id"] for session in response.json()["items"]] == [str(expected.id)]

    async def test_list_requires_permission(
        self, client: AsyncClient, create_auth_headers, user_jwt
    ) -> None:
        response = await client.get(api_path("sessions/"), headers=create_auth_headers(user_jwt))

        assert response.status_code == 403
        assert response.json()["error"]["code"] == "ACCESS_DENIED"
        assert response.json()["error"]["detail"]["permissions"] == ["user:view"]

    async def test_list_validates_pagination(self, client: AsyncClient, admin_headers) -> None:
        response = await client.get(api_path("sessions/"), headers=admin_headers, params={"page": 0, "page_size": 101})

        assert response.status_code == 422
        assert response.json()["error"]["code"] == "VALIDATION"
        errors = response.json()["error"]["detail"]
        assert {error["loc"][-1] for error in errors} == {"page", "page_size"}
