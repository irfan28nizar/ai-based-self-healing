import httpx
import pytest

from services.order import main as order_main


@pytest.mark.asyncio
async def test_dependency_unavailable_detail_does_not_leak_user_id(monkeypatch):
    async def boom(*args, **kwargs):
        raise httpx.ConnectError(
            "refused", request=httpx.Request("GET", "http://user-service/users/secret-user-id")
        )

    monkeypatch.setattr(order_main, "request_dependency", boom)
    transport = httpx.ASGITransport(app=order_main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/orders", json={"user_id": "secret-user-id", "item": "Mouse", "amount": 10}
        )
    assert response.status_code == 502
    assert "secret-user-id" not in response.text
    assert "http://" not in response.text
    assert response.json()["detail"] == "User service unavailable"
