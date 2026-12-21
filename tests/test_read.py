"""Tests for reading room data."""
import asyncio

import pytest

import adax

from .conftest import FakeResponse


def test_rate_limited_read_returns_none(heater, session):
    session.responses = [FakeResponse(status=402)]

    assert asyncio.run(heater.fetch_rooms_info()) is None
    assert session.token_requests == 1
    assert heater._access_token == "token1"


def test_read_retries_with_a_new_token(heater, session, monkeypatch):
    # The retry must not be refused by the rate limit.
    monkeypatch.setattr(adax, "RATE_LIMIT_SECONDS", 30)
    session.responses = [
        FakeResponse(status=403),
        FakeResponse(body={"rooms": [{"id": 1, "temperature": 2050}], "devices": []}),
    ]

    rooms = asyncio.run(heater.fetch_rooms_info())

    assert rooms[0]["temperature"] == 20.5
    assert session.token_requests == 2


def test_missing_room_values_are_none(heater, session):
    session.responses = [
        FakeResponse(
            body={
                "rooms": [
                    {"id": 1, "temperature": None, "targetTemperature": 2000},
                    {"id": 2, "heatingEnabled": None},
                ],
                "devices": [
                    {"id": 10, "roomId": 1, "energyWh": None},
                    {"id": 11, "roomId": 2, "energyWh": 120},
                ],
            }
        )
    ]

    rooms = asyncio.run(heater.fetch_rooms_info())

    assert rooms == [
        {"id": 1, "temperature": None, "targetTemperature": 20.0},
        {
            "id": 2,
            "heatingEnabled": None,
            "temperature": None,
            "targetTemperature": None,
            "energyWh": 120,
        },
    ]


ENERGY_LOG = {
    "fromTime": 1797217200000,
    "toTime": 1797735600000,
    "points": [
        {"fromTime": 1797217200000, "toTime": 1797303600000, "energyWh": 9990},
    ],
}


def test_fetch_room_energy_log(heater, session):
    session.responses = [FakeResponse(body=ENERGY_LOG)]

    assert asyncio.run(heater.fetch_room_energy_log(1)) == ENERGY_LOG


def test_fetch_room_energy_log_rate_limited(heater, session):
    session.responses = [FakeResponse(status=402)]

    assert asyncio.run(heater.fetch_room_energy_log(1)) is None


@pytest.mark.parametrize("token_status", [400, 401])
def test_rejected_credential_raises(heater, session, token_status):
    session.token_status = token_status

    with pytest.raises(adax.AdaxAuthError):
        asyncio.run(heater.fetch_rooms_info())


def test_refused_with_new_token_raises(heater, session):
    session.responses = [FakeResponse(status=401), FakeResponse(status=401)]

    with pytest.raises(adax.AdaxAuthError):
        asyncio.run(heater.fetch_rooms_info())

    assert session.token_requests == 2


def test_token_server_error_returns_none(heater, session):
    session.token_status = 500

    assert asyncio.run(heater.fetch_rooms_info()) is None


def test_get_adax_token_returns_none_by_default(session):
    session.token_status = 401

    assert asyncio.run(adax.get_adax_token(session, "account", "password")) is None
