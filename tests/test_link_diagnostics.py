"""Диагностика связи (rssi, snr, последняя связь) — у всех приборов, в том числе офлайн."""
from __future__ import annotations

import time
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from custom_components.waviot_home.coordinator import WaviotMainCoordinator
from custom_components.waviot_home.device import WaviotDeviceInfo
from custom_components.waviot_home.parser import parse_device_status, parse_link_info
from custom_components.waviot_home.sensor import (
    WaviotLastSeenSensor,
    WaviotRssiSensor,
    WaviotSnrSensor,
)

_OLD = int(time.time()) - 10 * 86400  # больше 2 суток: прибор офлайн


def test_link_info_reads_rssi_snr_and_last_seen():
    info = parse_link_info({"common": {"rssi": -101, "snr": 47, "time_saved": 1_700_000_000}})
    assert info == {
        "rssi": -101.0,
        "snr": 47.0,
        "last_seen": datetime.fromtimestamp(1_700_000_000, UTC),
    }


def test_link_info_without_common_is_none():
    assert parse_link_info(None) is None
    assert parse_link_info({}) is None


def test_link_info_missing_fields_stay_unknown_not_zero():
    assert parse_link_info({"common": {}}) == {"rssi": None, "snr": None, "last_seen": None}


def test_charger_rssi_50_marker_is_not_a_signal_level():
    """У зарядки rssi == 50 — служебный признак для порога связи, а не 50 дБм."""
    info = parse_link_info({"common": {"rssi": 50, "snr": 10, "time_saved": 1_700_000_000}})
    assert info["rssi"] is None and info["snr"] == 10.0


def test_link_info_is_available_for_offline_device_while_status_is_not():
    raw = {"common": {"rssi": -90, "snr": 5, "time_saved": _OLD}, "heartbeat": {"voltage": 3.5}}
    assert parse_device_status("phobos", raw) is None
    assert parse_link_info(raw)["last_seen"] == datetime.fromtimestamp(_OLD, UTC)


async def test_coordinator_keeps_link_for_offline_device():
    raw = {"common": {"rssi": -90, "snr": 5, "time_saved": _OLD}}
    account = MagicMock()
    account.async_call = AsyncMock(return_value={"7": raw})
    client = MagicMock()
    this = SimpleNamespace(
        _account=account,
        _client=client,
        _devices=[WaviotDeviceInfo(modem_id="7", hw_type="phobos", kind="phobos")],
        _async_add_instant_data=AsyncMock(),
        _async_add_relay_states=AsyncMock(),
        _read_requested={},
        _relay_timers={},
        link={},
    )
    data = await WaviotMainCoordinator._async_update_data(this)
    assert data == {}  # статуса нет — основные сущности недоступны
    assert this.link["7"]["rssi"] == -90.0  # а диагностика есть


def _sensor(cls, link):
    coordinator = MagicMock()
    coordinator.link = link
    coordinator.last_update_success = True
    return cls(coordinator, WaviotDeviceInfo(modem_id="7", hw_type="phobos", kind="phobos"))


def test_sensors_expose_link_values_with_units():
    link = {"7": {"rssi": -90.0, "snr": 5.0, "last_seen": datetime(2026, 1, 1, tzinfo=UTC)}}
    rssi, snr, seen = (_sensor(c, link) for c in (WaviotRssiSensor, WaviotSnrSensor, WaviotLastSeenSensor))
    assert (rssi.native_value, rssi.native_unit_of_measurement) == (-90.0, "dBm")
    assert (snr.native_value, snr.native_unit_of_measurement) == (5.0, "dB")
    assert seen.native_value == datetime(2026, 1, 1, tzinfo=UTC)
    assert seen.device_class == "timestamp"
    assert {rssi.unique_id, snr.unique_id, seen.unique_id} == {"7_rssi", "7_snr", "7_last_seen"}


def test_sensors_unavailable_without_link_data():
    sensor = _sensor(WaviotRssiSensor, {})
    assert sensor.available is False


def test_out_of_range_time_saved_gives_no_last_seen_instead_of_crashing():
    # время в миллисекундах вместо секунд не должно ронять опрос
    info = parse_link_info({"common": {"rssi": -90, "snr": 5, "time_saved": 1796126488000}})
    assert info["last_seen"] is None
    assert info["rssi"] == -90.0
