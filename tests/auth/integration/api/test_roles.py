import pytest
from httpx import AsyncClient, QueryParams

from tests.support.http import api_path


@pytest.mark.integration
@pytest.mark.auth
@pytest.mark.asyncio
class TestRolesHttpEndpoints:

    async def test_create_role(self, client: AsyncClient, admin_headers, role_repository) -> None:
        response = await client.post(
            api_path("roles/"),
            headers=admin_headers,
            json={"name": "api_role", "description": "API role", "security_level": 2, "permissions": ["user:view"]},
        )

        assert response.status_code == 201
        role = await role_repository.get_with_permission_by_name("api_role")
        assert role is not None
        assert role.security_level == 2
        assert {permission.name for permission in role.permissions} == {"user:view"}

    async def test_add_and_remove_role_permissions(
        self, client: AsyncClient, create_role, admin_headers, db_session
    ) -> None:
        role = await create_role()
        url = api_path(f"roles/{role.name}/permissions/")
        body = {"permission": ["user:view"]}

        add = await client.post(url, headers=admin_headers, json=body)

        assert add.status_code == 200
        await db_session.refresh(role, attribute_names=["permissions"])
        assert {permission.name for permission in role.permissions} == {"user:view"}

        remove = await client.request("DELETE", url, headers=admin_headers, json=body)

        assert remove.status_code == 200
        await db_session.refresh(role, attribute_names=["permissions"])
        assert not role.permissions

    async def test_list_roles(self, client: AsyncClient, admin_headers, create_role) -> None:
        lower = await create_role(name="api_alpha", security_level=2, permission_names={"user:view", "role:view"})
        await create_role(name="api_beta", security_level=3, permission_names={"user:view"})
        await create_role(name="api_high", security_level=7, permission_names={"user:view"})
        await create_role(name="api_low", security_level=1, permission_names={"user:view"})
        await create_role(name="api_without_permission", security_level=3)

        response = await client.get(
            api_path("roles/"),
            headers=admin_headers,
            params=QueryParams({
                "name": "API_",
                "min_security_level": 2,
                "max_security_level": 3,
                "permission_names": ["user:view", "role:view"],
                "sort": "security_level:desc",
                "page": 2,
                "page_size": 1,
            }),
        )

        assert response.status_code == 200
        page = response.json()
        assert (page["total"], page["page"], page["page_size"]) == (2, 2, 1)
        role, = page["items"]
        assert role["id"] == lower.id
        assert {permission["name"] for permission in role["permissions"]} == {"user:view", "role:view"}

    async def test_list_roles_by_exact_security_level(self, client: AsyncClient, admin_headers, create_role) -> None:
        role = await create_role(name="api_exact", security_level=3)
        await create_role(name="api_low", security_level=2)

        response = await client.get(
            api_path("roles/"), headers=admin_headers, params={"name": "api_", "security_level": 3},
        )

        assert response.status_code == 200
        assert response.json()["total"] == 1
        assert [item["id"] for item in response.json()["items"]] == [role.id]

    async def test_list_requires_permission(
        self, client: AsyncClient, create_auth_headers, user_jwt
    ) -> None:
        response = await client.get(api_path("roles/"), headers=create_auth_headers(user_jwt))

        assert response.status_code == 403
        assert response.json()["error"]["code"] == "ACCESS_DENIED"
        assert response.json()["error"]["detail"]["permissions"] == ["role:view"]

    async def test_list_validates_pagination(self, client: AsyncClient, admin_headers) -> None:
        response = await client.get(api_path("roles/"), headers=admin_headers, params={"page": 0, "page_size": 101})

        assert response.status_code == 422
        assert response.json()["error"]["code"] == "VALIDATION"
        errors = response.json()["error"]["detail"]
        assert {error["loc"][-1] for error in errors} == {"page", "page_size"}
