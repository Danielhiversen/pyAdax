"""Fixtures for the pyAdax tests."""
import asyncio
import json

import pytest

import adax

ROOMS = [
    {"id": 1, "targetTemperature": 5.0, "heatingEnabled": True},
    {"id": 2, "targetTemperature": 5.0, "heatingEnabled": True},
]


class FakeResponse:
    """A minimal aiohttp response."""

    def __init__(self, status=200, body=None, reason="OK"):
        self.status = status
        self.reason = reason
        self._body = body

    async def json(self):
        return self._body

    async def text(self):
        return json.dumps(self._body)


class FakeSession:
    """A websession that answers from queued responses.

    Control and content requests take the next response from `responses`;
    a queued exception is raised instead. When the queue is empty the
    request gets a 200. Token requests always succeed.
    """

    def __init__(self):
        self.responses = []
        self.requests = []
        self.token_requests = 0
        self.token_status = 200

    async def _answer(self, url, json_data):
        if url.endswith("/auth/token"):
            self.token_requests += 1
            return FakeResponse(
                status=self.token_status,
                body={"access_token": f"token{self.token_requests}"},
            )
        self.requests.append(json_data)
        # Give other tasks a chance to run, as a real request would.
        await asyncio.sleep(0)
        if not self.responses:
            return FakeResponse()
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response

    async def post(self, url, json=None, data=None, headers=None):
        return await self._answer(url, json)

    async def get(self, url, headers=None):
        return await self._answer(url, None)


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    """Remove the rate limit and make sleeps return at once."""
    monkeypatch.setattr(adax, "RATE_LIMIT_SECONDS", 0)
    real_sleep = asyncio.sleep

    async def fast_sleep(delay, result=None):
        return await real_sleep(0, result)

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)


@pytest.fixture
def session():
    return FakeSession()


@pytest.fixture
def heater(session):
    heater = adax.Adax("account", "password", session)
    heater._rooms = [dict(room) for room in ROOMS]
    return heater
