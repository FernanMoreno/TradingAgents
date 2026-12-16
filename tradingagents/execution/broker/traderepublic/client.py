"""Injectable Trade Republic login, HTTP and websocket client.

Session cookies are bearer credentials. They are held in the OS keyring by
default; the owner-only file store must be selected explicitly. PINs and OTPs
are used only for the login request and are never retained.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import re
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.cookiejar import Cookie
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote

import httpx

from tradingagents.execution.broker.port import BrokerError, BrokerUnknownResult
from tradingagents.execution.broker.traderepublic.models import TradeRepublicOrderRequest
from tradingagents.execution.broker.traderepublic.protocol import apply_delta, parse_frame

_PHONE = re.compile(r"^\+[1-9]\d{6,14}$")
_PROCESS_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_OTP = re.compile(r"^\d{4,8}$")
_COOKIE_DOMAIN = ".traderepublic.com"


class SessionStore(Protocol):
    def load(self, account: str) -> dict | None: ...

    def save(self, account: str, data: dict) -> None: ...

    def delete(self, account: str) -> None: ...


class MemorySessionStore:
    def __init__(self):
        self._data: dict[str, dict] = {}

    def load(self, account: str) -> dict | None:
        raw = self._data.get(account)
        return json.loads(json.dumps(raw)) if raw is not None else None

    def save(self, account: str, data: dict) -> None:
        self._data[account] = json.loads(json.dumps(data))

    def delete(self, account: str) -> None:
        self._data.pop(account, None)


class FileSessionStore:
    """Owner-only session file for headless hosts without an OS keyring."""

    def __init__(self, path: str | os.PathLike):
        self.path = Path(path).expanduser()

    def path_for(self, account: str) -> Path:
        return self.path

    def load(self, account: str) -> dict | None:
        if not self.path.exists():
            return None
        if self.path.stat().st_mode & 0o077:
            raise RuntimeError("Trade Republic session file must have mode 0600")
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return raw if isinstance(raw, dict) else None

    def save(self, account: str, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.path.parent, 0o700)
        temporary = self.path.with_name(f".{self.path.name}.{secrets.token_hex(4)}.tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(data, handle, separators=(",", ":"))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
            os.chmod(self.path, 0o600)
        finally:
            temporary.unlink(missing_ok=True)

    def delete(self, account: str) -> None:
        self.path.unlink(missing_ok=True)


class KeyringSessionStore:
    """Session storage backed by the operating system credential manager."""

    service = "tradingagents-traderepublic"

    def __init__(self):
        try:
            import keyring
            from keyring.backends import fail
        except ImportError as exc:
            raise RuntimeError("install the traderepublic extra to use the OS keyring") from exc
        if isinstance(keyring.get_keyring(), fail.Keyring):
            raise RuntimeError(
                "no OS keyring is available; explicitly select a private session file"
            )
        self._keyring = keyring

    def load(self, account: str) -> dict | None:
        raw = self._keyring.get_password(self.service, account)
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def save(self, account: str, data: dict) -> None:
        self._keyring.set_password(self.service, account, json.dumps(data, separators=(",", ":")))

    def delete(self, account: str) -> None:
        try:
            self._keyring.delete_password(self.service, account)
        except Exception as exc:
            if type(exc).__name__ not in {"PasswordDeleteError", "PasswordNotFoundException"}:
                raise


def default_session_store() -> SessionStore:
    kind = os.environ.get("TRADINGAGENTS_TR_SESSION_STORE", "keyring").strip().lower()
    if kind == "file":
        path = os.environ.get("TRADINGAGENTS_TR_SESSION_FILE", "").strip()
        if not path:
            raise RuntimeError("set TRADINGAGENTS_TR_SESSION_FILE when selecting file storage")
        return FileSessionStore(path)
    if kind != "keyring":
        raise RuntimeError("TRADINGAGENTS_TR_SESSION_STORE must be keyring or file")
    return KeyringSessionStore()


@dataclass(frozen=True)
class TRSettings:
    api_url: str = "https://api.traderepublic.com"
    ws_url: str = "wss://api.traderepublic.com"
    app_version: str = field(
        default_factory=lambda: os.environ.get("TR_APP_VERSION", "2.2649.28").strip()
    )
    platform: str = "web-pro"
    locale: str = field(default_factory=lambda: os.environ.get("TR_LOCALE", "en").strip())
    user_agent: str = field(default_factory=lambda: os.environ.get(
        "TR_USER_AGENT",
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36",
    ))
    ws_protocol_version: int = 31
    ws_client_info: dict = field(default_factory=lambda: {
        "platformId": "webtrading",
        "platformVersion": "chrome - 94.0.4606",
        "clientId": "app.traderepublic.com",
        "clientVersion": "5582",
    })
    http_timeout: float = 20.0
    request_timeout: float = 15.0
    order_timeout: float = 20.0
    session_refresh_after: float = 240.0
    poll_interval: float = 2.0


@dataclass
class LoginChallenge:
    process_id: str
    required_action: str | None
    expires_at: float


def _device_info(device_id: str, settings: TRSettings) -> str:
    chrome = re.search(r"Chrome/([\d.]+)", settings.user_agent)
    offset = datetime.now().astimezone().utcoffset()
    device = {
        "stableDeviceId": device_id,
        "browser": "Chrome",
        "browserVersion": chrome.group(1) if chrome else "",
        "os": "Linux",
        "osVersion": "x86_64",
        "timezone": os.environ.get("TZ", "Europe/Madrid"),
        "timezoneOffset": -int(offset.total_seconds() // 60) if offset else 0,
        "screen": "1920x1080x24",
        "preferredLanguages": [settings.locale],
        "numberOfCores": os.cpu_count() or 1,
    }
    return base64.b64encode(json.dumps(device, separators=(",", ":")).encode()).decode("ascii")


def normalize_phone(phone: str) -> str:
    cleaned = re.sub(r"[\s()/-]", "", phone or "")
    if cleaned.startswith("00"):
        cleaned = "+" + cleaned[2:]
    if not _PHONE.fullmatch(cleaned):
        raise ValueError("phone must be in international format")
    return cleaned


class TradeRepublicSession:
    """HTTP login and cookie lifecycle. The PIN and one-time code are not stored."""

    def __init__(
        self,
        phone: str | None,
        *,
        store: SessionStore | None = None,
        settings: TRSettings | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.store = store if store is not None else default_session_store()
        self.phone = normalize_phone(phone) if phone else None
        if self.phone is None and not isinstance(self.store, FileSessionStore):
            raise ValueError("phone is required for account-keyed session storage")
        self._store_account = self.phone or "file-session"
        self.settings = settings or TRSettings()
        self._http = httpx.AsyncClient(
            base_url=self.settings.api_url,
            headers={"User-Agent": self.settings.user_agent},
            timeout=self.settings.http_timeout,
            transport=transport,
            follow_redirects=False,
            trust_env=False,
        )
        state = self.store.load(self._store_account) or {}
        self.device_id = state.get("device_id") or secrets.token_hex(64)
        self._device_info_header = _device_info(self.device_id, self.settings)
        self._restore_cookies(state.get("cookies", []))
        # A cookie loaded from a store may already be expired. Only a refresh
        # performed by this client can establish its in-memory freshness time.
        self._last_refresh: float | None = None

    @property
    def has_session(self) -> bool:
        return any(
            cookie.name in {"tr_session", "tr_refresh"}
            and cookie.domain.endswith("traderepublic.com")
            for cookie in self._http.cookies.jar
        )

    def _headers(self) -> dict[str, str]:
        return {
            "X-TR-Device-Info": self._device_info_header,
            "X-TR-App-Version": self.settings.app_version,
            "X-Tr-Platform": self.settings.platform,
            "Accept-Language": self.settings.locale,
        }

    def _cookie(self, name: str) -> str | None:
        for cookie in self._http.cookies.jar:
            if cookie.name == name and cookie.domain.endswith("traderepublic.com"):
                return cookie.value
        return None

    def cookie_header(self) -> str:
        return "; ".join(
            f"{cookie.name}={cookie.value}"
            for cookie in self._http.cookies.jar
            if cookie.domain.endswith("traderepublic.com")
        )

    def _serialize_cookies(self) -> list[dict]:
        return [
            {
                "name": cookie.name,
                "value": cookie.value,
                "domain": cookie.domain,
                "path": cookie.path,
                "expires": cookie.expires,
                "secure": cookie.secure,
            }
            for cookie in self._http.cookies.jar
            if cookie.domain.endswith("traderepublic.com")
        ]

    def _restore_cookies(self, cookies: list[dict]) -> None:
        for item in cookies:
            if not isinstance(item, dict) or not item.get("name") or not item.get("value"):
                continue
            expires = item.get("expires")
            if expires and expires < time.time():
                continue
            domain = item.get("domain") or _COOKIE_DOMAIN
            self._http.cookies.jar.set_cookie(Cookie(
                version=0,
                name=str(item["name"]),
                value=str(item["value"]),
                port=None,
                port_specified=False,
                domain=domain,
                domain_specified=True,
                domain_initial_dot=domain.startswith("."),
                path=item.get("path") or "/",
                path_specified=True,
                secure=bool(item.get("secure", True)),
                expires=expires,
                discard=False,
                comment=None,
                comment_url=None,
                rest={"HttpOnly": ""},
            ))

    def _persist(self) -> None:
        self.store.save(self._store_account, {
            "version": 1,
            "device_id": self.device_id,
            "cookies": self._serialize_cookies(),
            "saved_at": datetime.now(timezone.utc).isoformat(),
        })

    async def _get_process(self, process_id: str) -> dict:
        response = await self._http.get(
            f"/api/v2/auth/web/login/processes/{process_id}", headers=self._headers()
        )
        if response.status_code >= 400:
            raise RuntimeError("Trade Republic login status could not be read")
        body = response.json()
        return body if isinstance(body, dict) else {}

    async def start_login(self, pin: str) -> LoginChallenge:
        if self.phone is None:
            raise ValueError("phone is required to sign in")
        if not isinstance(pin, str) or not pin or len(pin) > 256:
            raise ValueError("PIN/password must not be empty")
        self._http.cookies.clear()
        response = await self._http.post(
            "/api/v2/auth/web/login",
            json={"phoneNumber": self.phone, "pin": pin},
            headers=self._headers(),
        )
        if response.status_code >= 400:
            raise RuntimeError(f"Trade Republic login was refused (HTTP {response.status_code})")
        body = response.json()
        process_id = body.get("processId") if isinstance(body, dict) else None
        if not isinstance(process_id, str) or not _PROCESS_ID.fullmatch(process_id):
            raise RuntimeError("Trade Republic returned an invalid login challenge")
        process = await self._get_process(process_id)
        expiry = process.get("expiresAt")
        if isinstance(expiry, (int, float)):
            expires_at = expiry / 1000 if expiry > 1e11 else float(expiry)
        else:
            expires_at = time.time() + 120
        return LoginChallenge(process_id, process.get("requiredAction"), expires_at)

    async def complete_login(
        self, challenge: LoginChallenge, verification_code: str | None = None
    ) -> None:
        if verification_code is not None:
            code = verification_code.strip()
            if not _OTP.fullmatch(code):
                raise ValueError("verification code must contain 4 to 8 digits")
            response = await self._http.post(
                f"/api/v2/auth/web/login/processes/{challenge.process_id}/authenticator-verification",
                json={"code": code},
                headers=self._headers(),
            )
            if response.status_code >= 400:
                raise RuntimeError("Trade Republic rejected the verification code")
        await self.wait_for_app_confirmation(challenge)

    async def wait_for_app_confirmation(self, challenge: LoginChallenge) -> None:
        while True:
            process = await self._get_process(challenge.process_id)
            status = process.get("status")
            if status in {"CONFIRMED", "COMPLETED"} or self._cookie("tr_session"):
                break
            if status not in {"PENDING", None}:
                raise RuntimeError(f"Trade Republic login ended with status {status}")
            if time.time() >= challenge.expires_at:
                raise TimeoutError("Trade Republic login confirmation timed out")
            await asyncio.sleep(self.settings.poll_interval)
        await self._finish_login(challenge)

    async def login(self, pin: str, verification_code: str | None = None) -> None:
        challenge = await self.start_login(pin)
        if challenge.required_action == "AUTHENTICATOR_VERIFICATION" and verification_code is None:
            raise ValueError("Trade Republic requires an authenticator code")
        await self.complete_login(challenge, verification_code)

    async def _finish_login(self, challenge: LoginChallenge) -> None:
        for _ in range(5):
            if self._cookie("tr_session"):
                break
            if challenge.required_action is None:
                await self._get_process(challenge.process_id)
            if not self._cookie("tr_session"):
                await asyncio.sleep(self.settings.poll_interval)
        if not self._cookie("tr_session") and self._cookie("tr_refresh"):
            await self._http.get("/api/v1/auth/web/session", headers=self._headers())
        if not self._cookie("tr_session"):
            raise RuntimeError("Trade Republic confirmed login without providing a session")
        self._last_refresh = time.monotonic()
        self._persist()

    async def ensure_fresh(self, *, force: bool = False) -> None:
        if not self.has_session:
            raise RuntimeError("Trade Republic session is missing; sign in again")
        if not force and self._last_refresh is not None and (
            time.monotonic() - self._last_refresh < self.settings.session_refresh_after
        ):
            return
        response = await self._http.get("/api/v1/auth/web/session", headers=self._headers())
        if response.status_code >= 400:
            self._http.cookies.clear()
            self.store.delete(self._store_account)
            raise RuntimeError("Trade Republic session expired; sign in again")
        self._last_refresh = time.monotonic()
        self._persist()

    async def request(self, method: str, path: str, **kwargs) -> httpx.Response:
        if not path.startswith("/") or path.startswith("//"):
            raise ValueError("Trade Republic API path must be relative to the configured host")
        if self.has_session:
            await self.ensure_fresh()
        response = await self._http.request(method, path, headers=self._headers(), **kwargs)
        if response.status_code == 401:
            raise RuntimeError("Trade Republic session is no longer authorized")
        return response

    async def account(self) -> dict:
        response = await self.request("GET", "/api/v2/auth/account")
        if response.status_code >= 400:
            raise RuntimeError("Trade Republic account could not be read")
        body = response.json()
        if not isinstance(body, dict):
            raise ValueError("Trade Republic account response is malformed")
        return body

    async def logout(self) -> None:
        self._http.cookies.clear()
        self.store.delete(self._store_account)
        self._last_refresh = None

    async def aclose(self) -> None:
        await self._http.aclose()


class TRWebSocket:
    """Multiplex Trade Republic subscription frames without cross-request mixing."""

    def __init__(self, session: TradeRepublicSession, *, connect=None):
        self.session = session
        self.settings = session.settings
        self._connect_fn = connect
        self._connection = None
        self._reader: asyncio.Task | None = None
        self._subscriptions: dict[str, _Subscription] = {}
        self._next_id = 1
        self._lock = asyncio.Lock()
        self.connected_at: float | None = None

    @property
    def connected(self) -> bool:
        return self._connection is not None and self._reader is not None and not self._reader.done()

    async def connect(self) -> None:
        async with self._lock:
            if self.connected:
                return
            if self.session.has_session:
                await self.session.ensure_fresh()
            if self._connect_fn is None:
                from websockets.asyncio.client import connect

                self._connect_fn = connect
            headers = {"Cookie": self.session.cookie_header()} if self.session.has_session else {}
            connection = await self._connect_fn(
                self.settings.ws_url,
                additional_headers=headers,
                user_agent_header=self.settings.user_agent,
                open_timeout=20,
                max_size=2**24,
            )
            info = dict(self.settings.ws_client_info, locale=self.settings.locale)
            await connection.send(
                f"connect {self.settings.ws_protocol_version} "
                f"{json.dumps(info, separators=(',', ':'))}"
            )
            answer = await asyncio.wait_for(connection.recv(), timeout=20)
            if answer != "connected":
                await connection.close()
                raise RuntimeError("Trade Republic websocket handshake was refused")
            self._connection = connection
            self.connected_at = time.monotonic()
            self._reader = asyncio.create_task(self._read_loop(connection))

    async def _send(self, message: str) -> None:
        if self._connection is None:
            raise ConnectionError("Trade Republic websocket is not connected")
        await self._connection.send(message)

    async def subscribe(self, payload: dict) -> _Subscription:
        await self.connect()
        sub_id = str(self._next_id)
        self._next_id += 1
        sub = _Subscription(self, sub_id, payload)
        self._subscriptions[sub_id] = sub
        try:
            await self._send(f"sub {sub_id} {json.dumps(payload, separators=(',', ':'))}")
        except Exception:
            self._subscriptions.pop(sub_id, None)
            raise
        return sub

    async def unsubscribe(self, sub_id: str) -> None:
        if self._subscriptions.pop(sub_id, None) is None:
            return
        if self.connected:
            with contextlib.suppress(Exception):
                await self._send(f"unsub {sub_id}")

    async def request(self, payload: dict, timeout: float | None = None) -> Any:
        sub = await self.subscribe(payload)
        try:
            return await sub.get(timeout or self.settings.request_timeout)
        finally:
            await sub.close()

    async def _read_loop(self, connection) -> None:
        failure = None
        try:
            async for raw in connection:
                if isinstance(raw, bytes):
                    continue
                self._dispatch(raw)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            failure = ConnectionError(type(exc).__name__)
        finally:
            if self._connection is connection:
                self._connection = None
                self.connected_at = None
            if self._reader is asyncio.current_task():
                self._reader = None
            for sub_id, subscription in list(self._subscriptions.items()):
                self._subscriptions.pop(sub_id, None)
                subscription.publish(
                    "error" if failure is not None else "closed", failure,
                )

    def _dispatch(self, raw: str) -> None:
        if raw == "connected" or raw.startswith("echo"):
            return
        frame = parse_frame(raw)
        if frame is None:
            return
        sub = self._subscriptions.get(frame.sub_id)
        if sub is None:
            return
        if frame.code == "A":
            try:
                value = json.loads(frame.body) if frame.body else {}
            except ValueError:
                sub.last = None
                sub.publish("error", ValueError("Trade Republic returned invalid JSON"))
                return
            sub.last = frame.body
            sub.publish("data", value)
        elif frame.code == "D":
            if sub.last is None:
                return
            try:
                updated = apply_delta(sub.last, frame.body)
                value = json.loads(updated)
            except (ValueError, TypeError):
                sub.last = None
                sub.publish("error", ValueError("Trade Republic delta is malformed"))
                return
            sub.last = updated
            sub.publish("data", value)
        elif frame.code == "C":
            self._subscriptions.pop(sub.id, None)
            sub.publish("closed", None)
        elif frame.code == "E":
            sub.publish("error", RuntimeError("Trade Republic subscription failed"))

    async def close(self) -> None:
        connection, reader = self._connection, self._reader
        self._connection = None
        if connection is not None:
            with contextlib.suppress(Exception):
                await connection.close()
        if reader is not None:
            reader.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await reader
        self._reader = None
        for sub in self._subscriptions.values():
            sub.publish("error", ConnectionError("Trade Republic websocket closed"))
        self._subscriptions.clear()


class _Subscription:
    def __init__(self, client: TRWebSocket, sub_id: str, payload: dict):
        self.id = sub_id
        self.payload = payload
        self._client = client
        self._queue: asyncio.Queue = asyncio.Queue(maxsize=32)
        self.last: str | None = None
        self._overflowed = False

    def publish(self, kind: str, value: Any) -> None:
        if self._overflowed:
            return
        is_quote = self.payload.get("type") == "ticker"
        if self._queue.full():
            if kind == "data" and is_quote:
                self._queue.get_nowait()
            else:
                while not self._queue.empty():
                    self._queue.get_nowait()
                self._queue.put_nowait(("error", ConnectionError(
                    "Trade Republic subscription overflow; reconcile before continuing"
                )))
                self._overflowed = True
                return
        self._queue.put_nowait((kind, value))

    async def get(self, timeout: float | None = None):
        if timeout is None:
            kind, value = await self._queue.get()
        else:
            kind, value = await asyncio.wait_for(self._queue.get(), timeout)
        if kind == "data":
            return value
        if kind == "closed":
            raise EOFError("Trade Republic subscription closed")
        raise value

    async def close(self) -> None:
        await self._client.unsubscribe(self.id)


class TradeRepublicClient:
    """High-level API with one-shot websocket reads and non-retrying writes."""

    def __init__(self, session: TradeRepublicSession, *, ws: TRWebSocket | None = None):
        self.session = session
        self.ws = ws or TRWebSocket(session)
        self._account: dict | None = None

    async def aclose(self) -> None:
        await self.ws.close()
        await self.session.aclose()

    async def account(self) -> dict:
        self._account = await self.session.account()
        return self._account

    async def _query(self, payload: dict, timeout: float | None = None):
        return await self.ws.request(payload, timeout or self.session.settings.request_timeout)

    async def cash(self):
        return await self._query({"type": "cash"})

    async def available_cash(self):
        return await self._query({"type": "availableCash"})

    async def portfolio(self):
        account = self._account or await self.account()
        account_number = account.get("securitiesAccountNumber")
        if not account_number:
            raise ValueError("Trade Republic securities account is unavailable")
        return await self._query({"type": "compactPortfolioByType", "secAccNo": str(account_number)})

    async def orders(self, terminated: bool = False):
        payload: dict = {"type": "orders"}
        if terminated:
            payload["terminated"] = True
        return await self._query(payload)

    async def watchlists(self):
        response = await self.session.request("GET", "/api-gateway/watchlists/api/v2/watchlists")
        if response.status_code >= 400:
            raise RuntimeError("Trade Republic watchlists could not be read")
        body = response.json()
        if not isinstance(body, dict):
            raise ValueError("Trade Republic watchlists response is malformed")
        return body

    async def watchlist_items(self, watchlist_id: str):
        if not watchlist_id or "/" in watchlist_id:
            raise ValueError("watchlist id is invalid")
        path = f"/api-gateway/watchlists/api/v2/watchlists/{quote(watchlist_id, safe='')}/items"
        response = await self.session.request("GET", path)
        if response.status_code >= 400:
            raise RuntimeError("Trade Republic watchlist items could not be read")
        body = response.json()
        if not isinstance(body, dict):
            raise ValueError("Trade Republic watchlist response is malformed")
        return body

    async def instrument(self, isin: str):
        return await self._query({"type": "instrument", "id": isin})

    async def ticker(self, isin: str, exchange_id: str | None = None):
        instrument_id = f"{isin}.{exchange_id}" if exchange_id else isin
        return await self._query({"type": "ticker", "id": instrument_id})

    async def history(self, isin: str, range_: str = "1y", exchange_id: str | None = None):
        allowed = {"1d", "5d", "1m", "3m", "1y", "max"}
        if range_ not in allowed:
            raise ValueError("unsupported Trade Republic history range")
        instrument_id = f"{isin}.{exchange_id}" if exchange_id else isin
        return await self._query({"type": "aggregateHistoryLight", "range": range_, "id": instrument_id})

    async def price_for_order(self, isin: str, side: str, exchange_id: str):
        if side not in {"buy", "sell"}:
            raise ValueError("order side must be buy or sell")
        return await self._query({
            "type": "priceForOrder",
            "parameters": {"exchangeId": exchange_id, "instrumentId": isin, "type": side},
        })

    async def cancel_order(self, order_id: str):
        from uuid import UUID

        order_id = str(UUID(order_id))
        try:
            response = await self._query(
                {"type": "cancelOrder", "orderId": order_id},
                timeout=self.session.settings.order_timeout,
            )
        except Exception as exc:
            raise BrokerUnknownResult("Trade Republic cancel outcome is unknown; reconcile before retry") from exc
        if not isinstance(response, dict):
            raise BrokerUnknownResult("Trade Republic cancel acknowledgement is malformed")
        if response.get("status") == "failed":
            message = response.get("message")
            raise BrokerError(str(message)[:300] if isinstance(message, str) else "Trade Republic refused cancellation")
        if response.get("status") != "succeeded":
            raise BrokerUnknownResult("Trade Republic cancel outcome is unknown; reconcile before retry")
        return response

    async def portfolio_chart(self, range_: str = "1d", currency: str = "EUR"):
        if range_ not in {"1d", "1w", "1m", "3m", "1y", "max"}:
            raise ValueError("unsupported portfolio chart range")
        account = self._account or await self.account()
        sec_acc_no = account.get("securitiesAccountNumber")
        if not sec_acc_no:
            raise ValueError("Trade Republic securities account is unavailable")
        response = await self.session.request(
            "GET",
            "/api-gateway/portfolio-chart/v2/chart",
            params={
                "secAccNo": str(sec_acc_no),
                "range": range_,
                "currency": currency.upper(),
                "instrumentCategories": "brokerage,crypto",
            },
        )
        if response.status_code >= 400:
            raise RuntimeError("Trade Republic portfolio history could not be read")
        body = response.json()
        if not isinstance(body, dict):
            raise ValueError("Trade Republic portfolio history response is malformed")
        return body

    async def exchange_schedule(self, exchange_id: str):
        if not re.fullmatch(r"[A-Z0-9]{2,8}", exchange_id):
            raise ValueError("exchange id is invalid")
        response = await self.session.request(
            "GET", f"/api-gateway/instrument-universe/api/v1/exchanges/{exchange_id}/schedule"
        )
        if response.status_code >= 400:
            raise RuntimeError("Trade Republic exchange schedule could not be read")
        body = response.json()
        if not isinstance(body, dict):
            raise ValueError("Trade Republic exchange schedule response is malformed")
        return body

    async def search(self, query: str, *, asset_type: str = "stock", page: int = 1, page_size: int = 20):
        if not query.strip() or asset_type not in {"stock", "fund", "derivative", "crypto", "bond"}:
            raise ValueError("search query or asset type is invalid")
        return await self._query({
            "type": "neonSearch",
            "data": {"q": query.strip(), "page": page, "pageSize": page_size,
                     "filter": [{"key": "type", "value": asset_type}]},
        })

    async def submit_order(self, request: TradeRepublicOrderRequest):
        payload = request.to_payload()
        try:
            response = await self._query(payload, timeout=self.session.settings.order_timeout)
        except Exception as exc:
            raise BrokerUnknownResult("Trade Republic order outcome is unknown; reconcile before retry") from exc
        if not isinstance(response, dict):
            raise BrokerUnknownResult("Trade Republic order acknowledgement is malformed")
        if response.get("status") == "failed":
            message = response.get("message")
            raise BrokerError(str(message)[:300] if isinstance(message, str) else "Trade Republic rejected the order")
        if response.get("status") != "succeeded" or not response.get("orderId"):
            raise BrokerUnknownResult("Trade Republic order outcome is unknown; reconcile before retry")
        return {"order_id": str(response["orderId"]), "client_process_id": request.client_process_id,
                "status": "accepted"}
