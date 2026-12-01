"""Вода и газ: единицы и источник показаний — как в мобильном приложении."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest

from custom_components.waviot_home.api import WaviotApiError, WaviotClient
from custom_components.waviot_home.const import HW_TYPE_BETAR, HW_TYPE_GEFEST
from custom_components.waviot_home.coordinator import _EAV_READINGS, WaviotMainCoordinator
from custom_components.waviot_home.device import WaviotDeviceInfo
from custom_components.waviot_home.sensor import (
    WaviotHeatMeterSensor,
    WaviotWaterMeterSensor,
    _remove_legacy_gefest_water_sensors,
)


def _device(kind: str, hw_type: str) -> WaviotDeviceInfo:
    return WaviotDeviceInfo(modem_id="7", hw_type=hw_type, kind=kind)


# --- единицы воды -----------------------------------------------------------------------

def test_aqua_cold_water_is_cubic_meters_like_in_the_app():
    """liter_forw = 85.05 приложение показывает как 85.05 м³ (суточное значение 74120 л
    меньше текущих 85050 л), поэтому единица — м³, а не литры."""
    from homeassistant.const import UnitOfVolume

    sensor = WaviotWaterMeterSensor(
        MagicMock(), _device("aqua", "aqua2_stm"), "Холодная вода", UnitOfVolume.CUBIC_METERS
    )
    assert sensor.native_unit_of_measurement == "m³"


def test_gefest_is_heat_meter_in_gcal():
    sensor = WaviotHeatMeterSensor(MagicMock(), _device("gefest", "gefest_stm"))
    assert sensor.native_unit_of_measurement == "Gcal"
    assert sensor.device_class == "energy"
    assert sensor.unique_id == "7_heat"
    assert sensor.name == "Тепловая энергия"


def test_heat_sensor_reports_meter_from_status():
    coordinator = MagicMock()
    coordinator.data = {"7": {"meter": 12.5, "voltage": 3.5}}
    sensor = WaviotHeatMeterSensor(coordinator, _device("gefest", "gefest_stm"))
    assert sensor.native_value == 12.5


def test_legacy_gefest_water_sensor_is_removed_from_registry():
    registry = MagicMock()
    registry.async_get_entity_id.side_effect = lambda d, dom, uid: (
        "sensor.old" if uid == "7_meter" else None
    )
    devices = [_device("gefest", "gefest_stm"), WaviotDeviceInfo("8", "aqua2_stm", "aqua")]
    with patch("custom_components.waviot_home.sensor.er.async_get", return_value=registry):
        _remove_legacy_gefest_water_sensors(MagicMock(), devices)
    registry.async_remove.assert_called_once_with("sensor.old")
    registry.async_get_entity_id.assert_called_once()  # aqua не трогаем


# --- EAV ------------------------------------------------------------------------------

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


async def test_get_latest_eav_requests_like_the_app_and_returns_value():
    session = _Session({"7": [{"obis_code": "value", "timestamp": 1, "value": 1877.95}]})
    assert await WaviotClient(session).get_latest_eav("7", "jwt", "value") == 1877.95
    assert session.calls[0]["url"].endswith("/api/eav")
    assert session.calls[0]["params"] == {
        "type": "value", "obis_code": "value", "modem_id": "7", "limit": "1",
    }


@pytest.mark.parametrize(
    "body",
    [{}, {"7": []}, {"7": [{"value": None}]}, {"7": [{"value": "x"}]}, [], {"7": ["junk"]}],
)
async def test_get_latest_eav_none_when_no_usable_value(body):
    assert await WaviotClient(_Session(body)).get_latest_eav("7", "jwt", "value") is None


# --- бетар в координаторе -----------------------------------------------------------------

def _betar_self(client: MagicMock) -> SimpleNamespace:
    async def _call(func):
        return await func("jwt")

    account = MagicMock()
    account.async_call = AsyncMock(side_effect=_call)
    return SimpleNamespace(_account=account, _client=client)


async def test_betar_meter_and_voltage_filled_from_eav():
    client = MagicMock()

    async def _eav(modem_id, jwt, obis):
        return {"value": 1877.95, "voltage": 3.6}[obis]

    client.get_latest_eav = _eav
    status = {"meter": None, "voltage": None}
    await WaviotMainCoordinator._async_add_eav_readings(
        _betar_self(client), "7", status, _EAV_READINGS[HW_TYPE_BETAR]
    )
    assert status == {"meter": 1877.95, "voltage": 3.6}


async def test_gefest_meter_filled_from_eav_value_only():
    client = MagicMock()
    asked = []

    async def _eav(modem_id, jwt, obis):
        asked.append(obis)
        return 12.5

    client.get_latest_eav = _eav
    status = {"meter": None, "voltage": 3.5}
    await WaviotMainCoordinator._async_add_eav_readings(
        _betar_self(client), "7", status, _EAV_READINGS[HW_TYPE_GEFEST]
    )
    assert status == {"meter": 12.5, "voltage": 3.5}
    assert asked == ["value"]


@pytest.mark.parametrize(
    "error",
    [WaviotApiError(500, "boom"), aiohttp.ClientConnectionError("down"), TimeoutError()],
    ids=lambda e: type(e).__name__,
)
async def test_betar_eav_failure_keeps_unknown_and_does_not_raise(error):
    client = MagicMock()
    client.get_latest_eav = AsyncMock(side_effect=error)
    status = {"meter": None, "voltage": None}
    await WaviotMainCoordinator._async_add_eav_readings(
        _betar_self(client), "7", status, _EAV_READINGS[HW_TYPE_BETAR]
    )
    assert status == {"meter": None, "voltage": None}  # неизвестно, а не ложный 0
