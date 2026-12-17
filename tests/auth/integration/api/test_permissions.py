import pytest
from httpx import AsyncClient

from tests.support.http import api_path


@pytest.mark.integration
@pytest.mark.auth
@pytest.mark.asyncio
class TestPermissionsHttpEndpoints:

    async def test_create_and_delete_permission(
        self, client: AsyncClient, admin_headers, permission_repository
    ) -> None:
        name = "api:sample"

        create = await client.post(api_path("permissions/"), headers=admin_headers, json={"name": name})

        assert create.status_code == 201
        assert await permission_repository.get_permission_by_name(name) is not None

        delete = await client.delete(api_path(f"permissions/{name}/"), headers=admin_headers)

        assert delete.status_code == 204
        assert delete.content == b""
        assert await permission_repository.get_permission_by_name(name) is None

    async def test_list_permissions(self, client: AsyncClient, admin_headers, create_permissions) -> None:
        await create_permissions({"api:alpha", "api:beta", "other:view"})

        response = await client.get(
            api_path("permissions/"),
            headers=admin_headers,
            params={"name": "API:", "sort": "name:desc", "page": 2, "page_size": 1},
        )

        assert response.status_code == 200
        page = response.json()
        assert (page["total"], page["page"], page["page_size"]) == (2, 2, 1)
        permission, = page["items"]
        assert permission["name"] == "api:alpha"

        empty = await client.get(api_path("permissions/"), headers=admin_headers, params={"name": "does-not-exist"})
        assert empty.status_code == 200
        assert empty.json()["items"] == []
        assert empty.json()["total"] == 0

    async def test_list_requires_permission(
        self, client: AsyncClient, create_auth_headers, user_jwt
    ) -> None:
        response = await client.get(api_path("permissions/"), headers=create_auth_headers(user_jwt))

        assert response.status_code == 403
        assert response.json()["error"]["code"] == "ACCESS_DENIED"
        assert response.json()["error"]["detail"]["permissions"] == ["permission:view"]

    async def test_list_validates_pagination(self, client: AsyncClient, admin_headers) -> None:
        response = await client.get(api_path("permissions/"), headers=admin_headers, params={"page": 0, "page_size": 101})

        assert response.status_code == 422
        assert response.json()["error"]["code"] == "VALIDATION"
        errors = response.json()["error"]["detail"]
        assert {error["loc"][-1] for error in errors} == {"page", "page_size"}
