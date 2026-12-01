"""Состояние реле Фобоса в опросе: источник — журнал событий, а не застывшее поле статуса."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from custom_components.waviot_home.api import WaviotApiError, WaviotClient
from custom_components.waviot_home.coordinator import WaviotMainCoordinator
from custom_components.waviot_home.parser import parse_relay_command, parse_relay_state


def batch(*items: dict) -> dict:
    return {"data": {str(i): item for i, item in enumerate(items)}}


def relay(event: int, ts: int) -> dict:
    return {"type": 2, "event": event, "timestamp": ts}


# --- разбор журнала -----------------------------------------------------------------------

def test_latest_relay_event_wins_regardless_of_batch_order():
    # реальный журнал счётчика 11773968 от 01.12.2026: включено в 09:12:36, выключено в 09:13:30
    records = [batch(relay(6, 1796116410)), batch(relay(7, 1796116356))]
    assert parse_relay_state(records) == (False, 1796116410)
    assert parse_relay_state(list(reversed(records))) == (False, 1796116410)


def test_on_event_gives_relay_on():
    assert parse_relay_state([batch(relay(6, 100), relay(7, 200))]) == (True, 200)


def test_other_event_types_and_codes_are_ignored():
    records = [
        batch({"type": 3, "event": 255, "timestamp": 900}, {"type": 3, "event": 68, "timestamp": 800}),
        batch({"type": 2, "event": 9, "timestamp": 700}),
        batch(relay(7, 100)),
    ]
    assert parse_relay_state(records) == (True, 100)


@pytest.mark.parametrize(
    "records",
    [None, [], {}, [{}], [{"data": None}], [{"data": {"0": "junk"}}], [batch({"type": 2, "event": 6})]],
)
def test_no_usable_relay_event_gives_none(records):
    assert parse_relay_state(records) is None


# --- API ----------------------------------------------------------------------------------

class _Resp:
    status = 200

    def __init__(self, body):
        self._body = body

    async def text(self):
        return "ok"

    async def json(self, content_type=None):
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Session:
    def __init__(self, body):
        self._body = body
        self.calls = []

    def get(self, url, headers=None, params=None):
        self.calls.append({"url": url, "params": params})
        return _Resp(self._body)


async def test_get_relay_journal_requests_event_tag_and_drops_junk():
    session = _Session({"7": [batch(relay(6, 1)), "junk"]})
    records = await WaviotClient(session).get_relay_journal("7", "jwt")
    assert records == [batch(relay(6, 1))]
    assert session.calls[0]["url"].endswith("/api/roll")
    assert session.calls[0]["params"] == {"modem_id": "7", "tag": "electro5.event", "limit": "30"}


@pytest.mark.parametrize("body", [{}, [], {"7": None}])
async def test_get_relay_journal_empty_for_unexpected_body(body):
    assert await WaviotClient(_Session(body)).get_relay_journal("7", "jwt") == []


# --- координатор --------------------------------------------------------------------------

def _self(client: MagicMock) -> SimpleNamespace:
    async def _call(func):
        return await func("jwt")

    account = MagicMock()
    account.async_call = AsyncMock(side_effect=_call)
    return SimpleNamespace(_account=account, _client=client, _relay_timers={})


def _client(journal=None, commands=None) -> MagicMock:
    client = MagicMock()
    client.get_relay_journal = AsyncMock(return_value=journal or [])
    client.get_relay_command = AsyncMock(return_value=commands or [])
    return client


def command(value: int, ts: int) -> dict:
    return {"obis_code": "timer0_action", "timestamp": ts, "value": value}


async def test_journal_overrides_stale_status_field():
    status = {"on": True}  # поле статуса застыло на «включено»
    client = _client(journal=[batch(relay(6, 100))])
    await WaviotMainCoordinator._async_add_relay_state(_self(client), "7", status)
    assert status == {"on": False}


async def test_newer_command_beats_delayed_journal():
    # живой случай 01.12.2026: в журнале «включено» 09:15:00, команда «выключить» 09:15:29,
    # а событие о выключении ещё не пришло
    status = {"on": True}
    client = _client(journal=[batch(relay(7, 1796116500))], commands=[command(1, 1796116529)])
    await WaviotMainCoordinator._async_add_relay_state(_self(client), "7", status)
    assert status == {"on": False}


async def test_newer_journal_beats_older_command():
    status = {"on": False}
    client = _client(journal=[batch(relay(7, 1000))], commands=[command(1, 100)])
    await WaviotMainCoordinator._async_add_relay_state(_self(client), "7", status)
    assert status == {"on": True}


async def test_journal_within_clock_tolerance_does_not_beat_command():
    # часы прибора и сервера расходятся: событие «на минуту новее» команды — её следствие
    status = {"on": True}
    client = _client(journal=[batch(relay(7, 130))], commands=[command(1, 100)])
    await WaviotMainCoordinator._async_add_relay_state(_self(client), "7", status)
    assert status == {"on": False}


async def test_command_of_finished_relay_timer_is_ignored(monkeypatch):
    # таймер «выключить на 2 минуты» закончился, реле вернулось, а событие ещё не в журнале:
    # показываем состояние из журнала (до команды), а не «выключено»
    monkeypatch.setattr("custom_components.waviot_home.coordinator.time.time", lambda: 1000)
    me = _self(_client(journal=[batch(relay(7, 50))], commands=[command(1, 100)]))
    me._relay_timers["7"] = 220  # конец таймера уже прошёл
    status = {"on": False}
    await WaviotMainCoordinator._async_add_relay_state(me, "7", status)
    assert status == {"on": True}


async def test_command_during_relay_timer_still_counts(monkeypatch):
    monkeypatch.setattr("custom_components.waviot_home.coordinator.time.time", lambda: 150)
    me = _self(_client(journal=[batch(relay(7, 50))], commands=[command(1, 100)]))
    me._relay_timers["7"] = 220
    status = {"on": True}
    await WaviotMainCoordinator._async_add_relay_state(me, "7", status)
    assert status == {"on": False}


async def test_command_after_timer_end_counts(monkeypatch):
    monkeypatch.setattr("custom_components.waviot_home.coordinator.time.time", lambda: 1000)
    me = _self(_client(journal=[batch(relay(7, 50))], commands=[command(1, 500)]))
    me._relay_timers["7"] = 220  # новая команда позже таймера
    status = {"on": True}
    await WaviotMainCoordinator._async_add_relay_state(me, "7", status)
    assert status == {"on": False}


async def test_no_data_keeps_status_value():
    status = {"on": True}
    await WaviotMainCoordinator._async_add_relay_state(_self(_client()), "7", status)
    assert status == {"on": True}


ERRORS = [WaviotApiError(500, "boom"), aiohttp.ClientConnectionError("down"), TimeoutError()]


@pytest.mark.parametrize("error", ERRORS, ids=lambda e: type(e).__name__)
async def test_journal_failure_falls_back_to_command(error):
    client = _client(commands=[command(1, 100)])
    client.get_relay_journal = AsyncMock(side_effect=error)
    status = {"on": True}
    await WaviotMainCoordinator._async_add_relay_state(_self(client), "7", status)
    assert status == {"on": False}


@pytest.mark.parametrize("error", ERRORS, ids=lambda e: type(e).__name__)
async def test_total_failure_keeps_status_value_and_does_not_raise(error):
    client = MagicMock()
    client.get_relay_journal = AsyncMock(side_effect=error)
    client.get_relay_command = AsyncMock(side_effect=error)
    status = {"on": True}
    await WaviotMainCoordinator._async_add_relay_state(_self(client), "7", status)
    assert status == {"on": True}


# --- команда реле -------------------------------------------------------------------------

@pytest.mark.parametrize(
    "records, expected",
    [
        ([command(2, 5)], (True, 5)),
        ([command(1, 5)], (False, 5)),
        ([command(3, 5)], None),
        ([command(True, 5)], None),
        ([{"value": 1}], None),
        ([], None),
        (None, None),
    ],
)
def test_parse_relay_command(records, expected):
    assert parse_relay_command(records) == expected


async def test_get_relay_command_requests_timer0_action():
    session = _Session({"7": [command(1, 5)]})
    assert await WaviotClient(session).get_relay_command("7", "jwt") == [command(1, 5)]
    assert session.calls[0]["url"].endswith("/api/eav")
    assert session.calls[0]["params"] == {
        "type": "value", "obis_code": "timer0_action", "modem_id": "7", "limit": "1",
    }


async def test_relay_states_are_fetched_in_parallel_with_bounded_concurrency():
    from custom_components.waviot_home import coordinator as coordinator_module

    running = peak = 0

    async def _slow(modem_id, status):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0)  # отдаём управление: остальные приборы стартуют, пока этот «ждёт»
        await asyncio.sleep(0)
        running -= 1

    me = SimpleNamespace(_async_add_relay_state=_slow)
    statuses = [(str(i), {}) for i in range(coordinator_module.RELAY_STATE_CONCURRENCY * 3)]
    await WaviotMainCoordinator._async_add_relay_states(me, statuses)

    assert peak == coordinator_module.RELAY_STATE_CONCURRENCY
