import pytest


@pytest.fixture
def admin_headers(create_auth_headers, super_admin_user_jwt) -> dict[str, str]:
    return create_auth_headers(super_admin_user_jwt)
