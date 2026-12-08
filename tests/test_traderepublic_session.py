import asyncio
import json

import httpx
import pytest

from tradingagents.execution.broker.traderepublic.client import (
    FileSessionStore,
    MemorySessionStore,
    TradeRepublicSession,
    TRSettings,
)


def test_login_confirmation_persists_session_but_not_pin_or_auth_code():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path, dict(request.headers)))
        if request.url.path == "/api/v2/auth/web/login":
            body = json.loads(request.content)
            assert body["pin"] == "test-pin"
            return httpx.Response(200, json={"processId": "process-1"})
        if request.url.path == "/api/v2/auth/web/login/processes/process-1":
            return httpx.Response(
                200,
                json={"status": "CONFIRMED"},
                headers={"set-cookie": "tr_session=session-secret; Domain=.traderepublic.com; Path=/; Secure"},
            )
        if request.url.path == "/api/v2/auth/account":
            return httpx.Response(200, json={"securitiesAccountNumber": "fixture-account"})
        raise AssertionError(f"unexpected request path: {request.url.path}")

    store = MemorySessionStore()
    transport = httpx.MockTransport(handler)

    async def scenario():
        session = TradeRepublicSession(
            "+34000000000",
            store=store,
            settings=TRSettings(app_version="test-version", poll_interval=0),
            transport=transport,
        )
        await session.login("test-pin")
        assert await session.account() == {"securitiesAccountNumber": "fixture-account"}
        await session.aclose()

    asyncio.run(scenario())
    persisted = json.dumps(store.load("+34000000000"))
    assert "session-secret" in persisted
    assert "test-pin" not in persisted
    assert "+34000000000" not in persisted
    assert all("test-pin" not in repr(headers) for _, _, headers in calls)


def test_authenticator_login_requires_code_without_persisting_pin():
    verified = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal verified
        if request.url.path == "/api/v2/auth/web/login":
            return httpx.Response(200, json={"processId": "process-2"})
        if request.url.path == "/api/v2/auth/web/login/processes/process-2":
            return httpx.Response(
                200,
                json={"status": "CONFIRMED" if verified else "PENDING",
                      "requiredAction": "AUTHENTICATOR_VERIFICATION"},
            )
        if request.url.path.endswith("/authenticator-verification"):
            assert json.loads(request.content) == {"code": "123456"}
            verified = True
            return httpx.Response(
                200,
                json={"status": "CONFIRMED"},
                headers={"set-cookie": "tr_session=session-secret; Domain=.traderepublic.com; Path=/; Secure"},
            )
        raise AssertionError(f"unexpected request path: {request.url.path}")

    store = MemorySessionStore()
    transport = httpx.MockTransport(handler)

    async def scenario():
        session = TradeRepublicSession(
            "+34000000000",
            store=store,
            settings=TRSettings(app_version="test-version", poll_interval=0),
            transport=transport,
        )
        challenge = await session.start_login("test-pin")
        await session.complete_login(challenge, verification_code="123456")
        await session.aclose()

    asyncio.run(scenario())
    assert "test-pin" not in json.dumps(store.load("+34000000000"))


def test_file_session_store_uses_private_permissions(tmp_path):
    store = FileSessionStore(tmp_path / "private-session")
    store.save("+34000000000", {"cookies": []})
    path = store.path_for("+34000000000")
    assert path.stat().st_mode & 0o077 == 0
    assert store.load("+34000000000") == {"cookies": []}


def test_file_backed_session_can_load_without_phone(tmp_path):
    store = FileSessionStore(tmp_path / "private-session")
    store.save("login-account", {
        "device_id": "test-device-id",
        "cookies": [{
            "name": "tr_session",
            "value": "session-secret",
            "domain": ".traderepublic.com",
            "path": "/",
            "expires": None,
            "secure": True,
        }],
    })
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        assert request.headers.get("cookie") == "tr_session=session-secret"
        return httpx.Response(200, json={"securitiesAccountNumber": "fixture-account"})

    async def scenario():
        session = TradeRepublicSession(
            None,
            store=store,
            settings=TRSettings(app_version="test-version"),
            transport=httpx.MockTransport(handler),
        )
        assert session.phone is None
        assert session.has_session
        account = await session.account()
        await session.aclose()
        return account

    account = asyncio.run(scenario())

    assert account == {"securitiesAccountNumber": "fixture-account"}
    assert calls == ["/api/v1/auth/web/session", "/api/v2/auth/account"]


def test_restored_session_refreshes_before_first_authenticated_read(tmp_path):
    store = FileSessionStore(tmp_path / "private-session")
    store.save("login-account", {
        "device_id": "test-device-id",
        "saved_at": "2020-01-01T00:00:00+00:00",
        "cookies": [{
            "name": "tr_session",
            "value": "old-session-secret",
            "domain": ".traderepublic.com",
            "path": "/",
            "expires": None,
            "secure": True,
        }],
    })
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/api/v1/auth/web/session":
            return httpx.Response(
                200,
                headers={"set-cookie": "tr_session=refreshed-secret; Domain=.traderepublic.com; Path=/; Secure"},
            )
        if request.url.path == "/api/v2/auth/account":
            assert "tr_session=refreshed-secret" in request.headers.get("cookie", "")
            return httpx.Response(200, json={"securitiesAccountNumber": "fixture-account"})
        raise AssertionError(f"unexpected request path: {request.url.path}")

    async def scenario():
        session = TradeRepublicSession(
            None,
            store=store,
            settings=TRSettings(app_version="test-version"),
            transport=httpx.MockTransport(handler),
        )
        result = await session.account()
        await session.aclose()
        return result

    account = asyncio.run(scenario())

    assert account == {"securitiesAccountNumber": "fixture-account"}
    assert calls == ["/api/v1/auth/web/session", "/api/v2/auth/account"]


def test_phone_is_required_for_non_file_session_stores():
    with pytest.raises(ValueError, match="phone is required"):
        TradeRepublicSession(None, store=MemorySessionStore())


def test_file_backed_session_without_phone_cannot_start_login(tmp_path):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, json={})

    async def scenario():
        session = TradeRepublicSession(
            None,
            store=FileSessionStore(tmp_path / "private-session"),
            settings=TRSettings(app_version="test-version"),
            transport=httpx.MockTransport(handler),
        )
        with pytest.raises(ValueError, match="phone is required to sign in"):
            await session.start_login("test-pin")
        await session.aclose()

    asyncio.run(scenario())
    assert calls == []
