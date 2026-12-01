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
    RECONNECT_DELAY_MAX,
    RECONNECT_DELAY_MIN,
    WaviotEventsClient,
    _jwt_expires_at,
    _Unauthorized,
    _Unavailable,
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
        self.timeouts: list[float | None] = []  # с какими таймаутами клиент ждал сообщения
        self.closed = False

    async def send_str(self, data: str) -> None:
        self.sent.append(data)

    async def receive(self, timeout: float | None = None):
        assert self._incoming, "сценарий исчерпан: клиент ждёт сообщение, которого нет"
        self.timeouts.append(timeout)
        item = self._incoming.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    async def close(self) -> None:
        self.closed = True


def make_client(jwt: str, refreshed_jwt: str | None = None):
    account = SimpleNamespace(jwt=jwt, async_refresh=AsyncMock(return_value=refreshed_jwt))
    def coordinator():
        return SimpleNamespace(
            data={}, async_set_updated_data=MagicMock(), async_request_refresh=AsyncMock()
        )

    main, leak, charging = coordinator(), coordinator(), coordinator()
    client = WaviotEventsClient(MagicMock(), account, main, leak, charging)
    return client, account, main, leak, charging


def patch_session(monkeypatch, *outcomes):
    """Подменяет сессию HA: каждый ws_connect() отдаёт следующий FakeWS или бросает исключение."""
    queue = list(outcomes)

    async def ws_connect(url, heartbeat=None):
        item = queue.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    session = SimpleNamespace(ws_connect=ws_connect)
    monkeypatch.setattr(
        "custom_components.waviot_home.events_client.async_get_clientsession",
        lambda hass: session,
    )


def good_ws() -> FakeWS:
    return FakeWS([text("Authorized to 99999999999"), SimpleNamespace(type=CLOSED, data=None)])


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


async def test_reauth_is_scheduled_by_the_servers_announced_expiry():
    client, *_ = make_client(make_jwt(time.time() + 600))
    ws = FakeWS([SimpleNamespace(type=CLOSED, data=None)])

    await client._listen(ws, time.time() + 3600)

    # за минуту до объявленного часа
    assert 3400 < ws.timeouts[0] <= 3540


async def test_wrong_host_clock_cannot_turn_reauth_into_a_tight_loop():
    client, *_ = make_client(make_jwt(time.time() + 600))
    ws = FakeWS([SimpleNamespace(type=CLOSED, data=None)])

    # часы хоста спешат: объявленный сервером срок для них давно в прошлом
    await client._listen(ws, time.time() - 7200)

    assert ws.timeouts[0] >= 300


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


async def test_unavailable_reply_does_not_force_token_refresh():
    client, account, *_ = make_client(make_jwt(time.time() + 600))

    with pytest.raises(_Unavailable):
        await client._authorize(FakeWS([text("Unavailable")]))

    assert client._refresh_next is False
    account.async_refresh.assert_not_awaited()


async def test_listen_returns_on_unavailable_without_marking_refresh():
    client, *_ = make_client(make_jwt(time.time() + 600))

    await client._listen(FakeWS([text("Unavailable")]), time.time() + 600)

    assert client._refresh_next is False


async def test_unavailable_at_connect_counts_as_failure_and_keeps_token(monkeypatch):
    client, account, *_ = make_client(make_jwt(time.time() + 600))
    patch_session(monkeypatch, FakeWS([text("Unavailable")]))

    assert await client._connect_once() is False

    account.async_refresh.assert_not_awaited()


def test_reconnect_delay_is_jittered_within_bounds():
    client, *_ = make_client("x")

    first = [client._reconnect_delay() for _ in range(200)]
    client._consecutive_failures = 50
    capped = [client._reconnect_delay() for _ in range(200)]

    assert all(RECONNECT_DELAY_MIN * 0.8 <= d <= RECONNECT_DELAY_MIN * 1.2 for d in first)
    assert all(RECONNECT_DELAY_MAX * 0.8 <= d <= RECONNECT_DELAY_MAX * 1.2 for d in capped)
    # без разброса клиенты возвращались бы синхронно, в том числе на потолке паузы
    assert len(set(first)) > 1 and len(set(capped)) > 1


async def test_first_connection_does_not_request_catch_up(monkeypatch):
    client, _, main, leak, charging = make_client(make_jwt(time.time() + 600))
    patch_session(monkeypatch, good_ws())

    assert await client._connect_once() is True

    for coordinator in (main, leak, charging):
        coordinator.async_request_refresh.assert_not_awaited()


async def test_connection_after_failed_attempt_requests_catch_up(monkeypatch):
    client, _, main, leak, charging = make_client(make_jwt(time.time() + 600))
    patch_session(monkeypatch, OSError("нет сети"), good_ws())

    assert await client._connect_once() is False
    assert await client._connect_once() is True

    for coordinator in (main, leak, charging):
        coordinator.async_request_refresh.assert_awaited_once()


async def test_connection_after_dropped_connection_requests_catch_up(monkeypatch):
    client, _, main, leak, charging = make_client(make_jwt(time.time() + 600))
    patch_session(monkeypatch, good_ws(), good_ws())

    await client._connect_once()  # первое подключение, потом обрыв
    await client._connect_once()

    for coordinator in (main, leak, charging):
        coordinator.async_request_refresh.assert_awaited_once()


async def test_catch_up_skips_missing_coordinators(monkeypatch):
    account = SimpleNamespace(jwt=make_jwt(time.time() + 600), async_refresh=AsyncMock())
    main = SimpleNamespace(data={}, async_set_updated_data=MagicMock(), async_request_refresh=AsyncMock())
    client = WaviotEventsClient(MagicMock(), account, main, None, None)
    patch_session(monkeypatch, OSError("нет сети"), good_ws())

    await client._connect_once()
    await client._connect_once()

    main.async_request_refresh.assert_awaited_once()


async def test_resync_frame_triggers_catch_up_and_is_not_applied_as_device_event():
    client, _, main, leak, charging = make_client(make_jwt(time.time() + 600))
    ws = FakeWS(
        [frame(kind="resync", modem_id="", timestamp=1), SimpleNamespace(type=CLOSED, data=None)]
    )

    await client._listen(ws, time.time() + 600)

    for coordinator in (main, leak, charging):
        coordinator.async_request_refresh.assert_awaited_once()
        coordinator.async_set_updated_data.assert_not_called()


def test_handle_frame_reports_resync_only_for_resync_frames():
    client, *_ = make_client("x")

    assert client._handle_frame(json.dumps({"kind": "resync"})) is True
    assert client._handle_frame(json.dumps({"kind": "leak", "modem_id": "1", "bool": True})) is False
    assert client._handle_frame("не json") is False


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


def test_stale_relay_event_does_not_override_newer_one():
    # реальный порядок из живой проверки: команда «выключить» (08:48:46) пришла раньше
    # журнала, в котором «включено» стоит временем 08:48:16
    client, _, main, _, _ = make_client("x")

    client._handle_frame(json.dumps({"kind": "relay", "modem_id": "5", "timestamp": 1796114926, "obis_code": "timer0_action", "bool": False}))
    client._handle_frame(json.dumps({"kind": "relay", "modem_id": "5", "timestamp": 1796114896, "event_code": 519, "bool": True}))

    main.async_set_updated_data.assert_called_once_with({"5": {"on": False}})


def test_event_with_equal_timestamp_is_applied_in_arrival_order():
    client, _, main, _, _ = make_client("x")

    client._handle_frame(json.dumps({"kind": "relay", "modem_id": "5", "timestamp": 100, "bool": True}))
    client._handle_frame(json.dumps({"kind": "relay", "modem_id": "5", "timestamp": 100, "bool": False}))

    assert main.async_set_updated_data.call_count == 2


def test_stale_check_is_per_modem_and_per_kind():
    client, _, main, leak, _ = make_client("x")

    client._handle_frame(json.dumps({"kind": "relay", "modem_id": "5", "timestamp": 200, "bool": True}))
    client._handle_frame(json.dumps({"kind": "relay", "modem_id": "6", "timestamp": 100, "bool": True}))
    client._handle_frame(json.dumps({"kind": "leak", "modem_id": "5", "timestamp": 100, "bool": True}))

    assert main.async_set_updated_data.call_count == 2
    assert leak.async_set_updated_data.call_count == 1


def test_event_without_timestamp_is_always_applied():
    client, _, main, _, _ = make_client("x")

    client._handle_frame(json.dumps({"kind": "relay", "modem_id": "5", "timestamp": 200, "bool": True}))
    client._handle_frame(json.dumps({"kind": "relay", "modem_id": "5", "bool": False}))

    assert main.async_set_updated_data.call_count == 2


def test_event_with_far_future_timestamp_does_not_freeze_later_events():
    # часы прибора ушли вперёд: такое событие применяем, но не запоминаем как «последнее»
    client, _, main, _, _ = make_client("x")
    future = int(time.time()) + 86400

    client._handle_frame(json.dumps({"kind": "relay", "modem_id": "5", "timestamp": future, "bool": True}))
    client._handle_frame(json.dumps({"kind": "relay", "modem_id": "5", "timestamp": int(time.time()), "bool": False}))

    assert main.async_set_updated_data.call_count == 2


async def test_catch_up_forgets_event_order_from_before_the_gap():
    client, _, main, _, _ = make_client("x")
    now = int(time.time())
    client._handle_frame(json.dumps({"kind": "relay", "modem_id": "5", "timestamp": now, "bool": True}))

    await client._catch_up()
    client._handle_frame(json.dumps({"kind": "relay", "modem_id": "5", "timestamp": now - 60, "bool": False}))

    assert main.async_set_updated_data.call_count == 2
