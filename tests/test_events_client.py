"""Тесты клиента мгновенных событий: протокол WebSocket и применение кадров к координаторам."""
from __future__ import annotations

import base64
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from custom_components.waviot_home.const import EVSE_STATE_CHARGING
from custom_components.waviot_home.events_client import (
    WaviotEventsClient,
    _jwt_expires_at,
    _Unauthorized,
)

TEXT = aiohttp.WSMsgType.TEXT
CLOSED = aiohttp.WSMsgType.CLOSED


def make_jwt(exp: float) -> str:
    # облако WAVIoT отдаёт payload в стандартном base64 (с "+", "/", "="), не url-safe
    payload = base64.b64encode(json.dumps({"exp": exp, "name": "тест~~??"}).encode()).decode()
    return f"h.{payload}.s"


def text(data: str) -> SimpleNamespace:
    return SimpleNamespace(type=TEXT, data=data)


def frame(**fields) -> SimpleNamespace:
    return text(json.dumps(fields))


class FakeWS:
    """Сценарий входящих сообщений; исключение в списке выбрасывается из receive()."""

    def __init__(self, incoming: list) -> None:
        self._incoming = list(incoming)
        self.sent: list[str] = []
        self.closed = False

    async def send_str(self, data: str) -> None:
        self.sent.append(data)

    async def receive(self, timeout: float | None = None):
        assert self._incoming, "сценарий исчерпан: клиент ждёт сообщение, которого нет"
        item = self._incoming.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    async def close(self) -> None:
        self.closed = True


def make_client(jwt: str, refreshed_jwt: str | None = None):
    account = SimpleNamespace(jwt=jwt, async_refresh=AsyncMock(return_value=refreshed_jwt))
    main = SimpleNamespace(data={}, async_set_updated_data=MagicMock())
    leak = SimpleNamespace(data={}, async_set_updated_data=MagicMock())
    charging = SimpleNamespace(data={}, async_set_updated_data=MagicMock())
    client = WaviotEventsClient(MagicMock(), account, main, leak, charging)
    return client, account, main, leak, charging


def test_jwt_expires_at_reads_exp_from_standard_base64():
    exp = time.time() + 600
    assert _jwt_expires_at(make_jwt(exp)) == pytest.approx(exp)


@pytest.mark.parametrize("token", ["", "abc", "a.b.c", "a.e30=.c"])
def test_jwt_expires_at_returns_none_for_malformed_token(token):
    assert _jwt_expires_at(token) is None


async def test_authorize_sends_current_token_and_returns_server_expiry():
    jwt = make_jwt(time.time() + 600)
    client, account, *_ = make_client(jwt)
    ws = FakeWS([text("Authorized to 1234567890")])

    expires_at = await client._authorize(ws)

    assert ws.sent == [jwt]
    assert expires_at == 1234567890
    account.async_refresh.assert_not_awaited()


async def test_authorize_refreshes_token_that_is_about_to_expire():
    fresh = make_jwt(time.time() + 600)
    client, account, *_ = make_client(make_jwt(time.time() + 10), refreshed_jwt=fresh)
    ws = FakeWS([text("Authorized to 1")])

    await client._authorize(ws)

    assert ws.sent == [fresh]
    account.async_refresh.assert_awaited_once()


async def test_unauthorized_reply_makes_next_attempt_use_fresh_token():
    stale = make_jwt(time.time() + 600)
    fresh = make_jwt(time.time() + 900)
    client, account, *_ = make_client(stale, refreshed_jwt=fresh)

    with pytest.raises(_Unauthorized):
        await client._authorize(FakeWS([text("Unauthorized")]))
    account.async_refresh.assert_not_awaited()

    ws = FakeWS([text("Authorized to 1")])
    await client._authorize(ws)

    assert ws.sent == [fresh]
    account.async_refresh.assert_awaited_once()


async def test_authorize_fails_when_server_closes_connection():
    client, *_ = make_client(make_jwt(time.time() + 600))

    with pytest.raises(ConnectionError):
        await client._authorize(FakeWS([SimpleNamespace(type=CLOSED, data=None)]))


async def test_listen_applies_events_and_returns_on_close():
    client, _, main, leak, charging = make_client(make_jwt(time.time() + 600))
    ws = FakeWS(
        [
            frame(kind="leak", modem_id="1", bool=True),
            frame(kind="relay", modem_id="2", bool=False),
            frame(kind="charger_state", modem_id="3", value=EVSE_STATE_CHARGING),
            SimpleNamespace(type=CLOSED, data=None),
        ]
    )

    await client._listen(ws, time.time() + 600)

    leak.async_set_updated_data.assert_called_once_with({"1": True})
    main.async_set_updated_data.assert_called_once_with({"2": {"on": False}})
    status = charging.async_set_updated_data.call_args.args[0]["3"]
    assert status["state"] == EVSE_STATE_CHARGING and status["on"] is True


async def test_listen_sends_fresh_token_when_receive_times_out():
    fresh = make_jwt(time.time() + 900)
    client, account, *_ = make_client(make_jwt(time.time() + 10), refreshed_jwt=fresh)
    ws = FakeWS([TimeoutError(), text("Authorized to 99"), SimpleNamespace(type=CLOSED, data=None)])

    await client._listen(ws, time.time() + 10)

    assert ws.sent == [fresh]
    account.async_refresh.assert_awaited_once()


async def test_listen_does_not_refresh_token_that_is_still_fresh():
    current = make_jwt(time.time() + 600)
    client, account, *_ = make_client(current)
    ws = FakeWS([TimeoutError(), SimpleNamespace(type=CLOSED, data=None)])

    await client._listen(ws, time.time() + 600)

    assert ws.sent == [current]
    account.async_refresh.assert_not_awaited()


async def test_listen_returns_on_unauthorized_and_asks_for_fresh_token_next_time():
    client, *_ = make_client(make_jwt(time.time() + 600))

    await client._listen(FakeWS([text("Unauthorized")]), time.time() + 600)

    assert client._refresh_next is True


def test_handle_frame_ignores_garbage():
    client, _, main, leak, charging = make_client("x")

    for raw in ["не json", "[1, 2]", "null", json.dumps({"kind": "leak"}), json.dumps({"modem_id": "1"})]:
        client._handle_frame(raw)
    client._handle_frame(json.dumps({"kind": "unknown", "modem_id": "1"}))

    for coordinator in (main, leak, charging):
        coordinator.async_set_updated_data.assert_not_called()


def test_charger_power_uses_exact_obis_not_substring():
    client, _, _, _, charging = make_client("x")
    prefix = "CHARGER_DEVICE_EVSE_SHORT_NEW_CMD_"

    client._handle_frame(json.dumps({"kind": "charger_power", "modem_id": "5", "obis_code": prefix + "max_power_limit", "value": 11000}))
    client._handle_frame(json.dumps({"kind": "charger_power", "modem_id": "5", "obis_code": prefix + "inst_power", "value": 3500}))

    # data у заглушки координатора не обновляется, поэтому каждый вызов считается от пустого
    first, second = (c.args[0]["5"] for c in charging.async_set_updated_data.call_args_list)
    assert first == {"max_power_limit": 11000.0}
    assert second == {"power": 3500.0}


def test_charger_relay_sets_on_flag():
    client, _, _, _, charging = make_client("x")

    client._handle_frame(json.dumps({"kind": "charger_relay", "modem_id": "5", "bool": True}))

    charging.async_set_updated_data.assert_called_once_with({"5": {"on": True}})
