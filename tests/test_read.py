"""Tests for reading room data."""
import asyncio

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
