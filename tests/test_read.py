"""Tests for reading room data."""
import asyncio

from .conftest import FakeResponse


def test_rate_limited_read_returns_none(heater, session):
    session.responses = [FakeResponse(status=402)]

    assert asyncio.run(heater.fetch_rooms_info()) is None
    assert session.token_requests == 1
    assert heater._access_token == "token1"
