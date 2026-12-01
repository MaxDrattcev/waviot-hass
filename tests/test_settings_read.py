"""Команда чтения настроек Фобоса: облако отдаёт их только после запроса к прибору."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from custom_components.waviot_home.api import PHOBOS_READ_COMMANDS, WaviotApiError, WaviotClient
from custom_components.waviot_home.coordinator import WaviotMainCoordinator

MODEM = "11773968"


class _Resp:
    status = 200

    async def text(self):
        return "ok"

    async def json(self, content_type=None):
        return {MODEM: {"bd_id": "bd-1"}}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Session:
    def __init__(self):
        self.posts = []

    def post(self, url, headers=None, params=None, json=None):
        self.posts.append({"params": params, "json": json})
        return _Resp()


async def test_request_read_sends_cmd_with_null_data_without_waiting():
    session = _Session()
    await WaviotClient(session).phobos_request_read(MODEM, "jwt", "powersharing")
    assert session.posts == [{"params": {"modem_id": MODEM}, "json": {"cmd": "powersharing", "data": None}}]


def _self(client: MagicMock) -> SimpleNamespace:
    async def _call(func):
        return await func("jwt")

    account = MagicMock()
    account.async_call = AsyncMock(side_effect=_call)
    return SimpleNamespace(_account=account, _client=client, _read_requested={})


def _known() -> dict:
    return {key: 1 for key in PHOBOS_READ_COMMANDS}


async def test_reads_only_unknown_settings_and_only_once():
    client = MagicMock()
    client.phobos_request_read = AsyncMock()
    me = _self(client)
    status = _known() | {"power_limit": None, "powersharing_enabled": None}

    first = await WaviotMainCoordinator._async_request_unknown_settings(me, MODEM, status)
    second = await WaviotMainCoordinator._async_request_unknown_settings(me, MODEM, status)

    sent = sorted(call.args[2] for call in client.phobos_request_read.await_args_list)
    assert sent == sorted(["0.0.17.0.0.255_3", "powersharing"])
    assert (first, second) == (True, False)


async def test_nothing_requested_when_all_known():
    client = MagicMock()
    client.phobos_request_read = AsyncMock()
    sent = await WaviotMainCoordinator._async_request_unknown_settings(
        _self(client), MODEM, _known()
    )
    client.phobos_request_read.assert_not_awaited()
    assert sent is False


@pytest.mark.parametrize(
    "error",
    [WaviotApiError(500, "boom"), aiohttp.ClientConnectionError("down"), TimeoutError()],
    ids=lambda e: type(e).__name__,
)
async def test_failed_request_does_not_raise_and_is_retried_next_poll(error):
    client = MagicMock()
    client.phobos_request_read = AsyncMock(side_effect=error)
    me = _self(client)
    status = _known() | {"time_turn_off": None}

    await WaviotMainCoordinator._async_request_unknown_settings(me, MODEM, status)
    assert me._read_requested == {}

    client.phobos_request_read = AsyncMock()
    await WaviotMainCoordinator._async_request_unknown_settings(me, MODEM, status)
    client.phobos_request_read.assert_awaited_once()


async def test_followup_refresh_scheduled_when_read_requested(monkeypatch):
    from custom_components.waviot_home import coordinator as coordinator_module

    scheduled = []
    monkeypatch.setattr(
        coordinator_module, "async_call_later",
        lambda hass, delay, action: scheduled.append(delay) or (lambda: None),
    )
    me = SimpleNamespace(hass=MagicMock(), _followup_cancels=[], _followup_refresh=MagicMock())
    WaviotMainCoordinator._schedule_followup_refresh(me)
    assert scheduled == list(coordinator_module.READ_FOLLOWUP_DELAYS)
    assert len(me._followup_cancels) == len(scheduled)


async def test_unanswered_read_is_retried_after_interval(monkeypatch):
    from custom_components.waviot_home import coordinator as coordinator_module

    clock = [1000.0]
    monkeypatch.setattr(coordinator_module.time, "monotonic", lambda: clock[0])
    client = MagicMock()
    client.phobos_request_read = AsyncMock()
    me = _self(client)
    status = _known() | {"powersharing_enabled": None}

    await WaviotMainCoordinator._async_request_unknown_settings(me, MODEM, status)
    clock[0] += coordinator_module.READ_RETRY_INTERVAL - 1
    await WaviotMainCoordinator._async_request_unknown_settings(me, MODEM, status)
    assert client.phobos_request_read.await_count == 1  # рано
    clock[0] += 2
    await WaviotMainCoordinator._async_request_unknown_settings(me, MODEM, status)
    assert client.phobos_request_read.await_count == 2  # прибор молчит — повторяем
