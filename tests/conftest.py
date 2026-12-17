import pytest

TEST_ADMIN_TOKEN = "test-admin-token-0123456789"
ADMIN_HEADERS = {"Authorization": f"Bearer {TEST_ADMIN_TOKEN}"}


@pytest.fixture(autouse=True)
def admin_token_for_tests(monkeypatch):
    """Guarded endpoints fail closed without a token, so every test gets a known one."""
    monkeypatch.setenv("ADMIN_TOKEN", TEST_ADMIN_TOKEN)
