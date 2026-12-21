"""Tests for setting the target temperature."""
import asyncio

import pytest
from aiohttp import ClientError

import adax

from .conftest import FakeResponse


def run(coro):
    return asyncio.run(coro)


def test_writes_are_merged(heater, session):
    async def scenario():
        await asyncio.gather(
            heater.set_room_target_temperature(1, 20, True),
            heater.set_room_target_temperature(2, 21, False),
        )

    run(scenario())

    assert session.requests == [
        {
            "rooms": [
                {"id": 1, "heatingEnabled": True, "targetTemperature": "2000"},
                {"id": 2, "heatingEnabled": False, "targetTemperature": "2100"},
            ]
        }
    ]
    assert heater._rooms[0]["targetTemperature"] == 20.0
    assert heater._rooms[1]["heatingEnabled"] is False
    assert heater._write_task is None
    assert heater._pending_writes == {"rooms": []}


@pytest.mark.parametrize(
    ("response", "message"),
    [
        pytest.param(
            FakeResponse(status=500, reason="Server error"),
            "Failed to set target temperature",
            id="non_200",
        ),
        pytest.param(
            ClientError("down"),
            "Failed to set target temperature: down",
            id="client_error",
        ),
    ],
)
def test_failed_write_raises_for_all_callers(heater, session, response, message):
    # The write is retried once.
    session.responses = [response, response]

    async def scenario():
        return await asyncio.gather(
            heater.set_room_target_temperature(1, 20, True),
            heater.set_room_target_temperature(2, 21, True),
            return_exceptions=True,
        )

    results = run(scenario())

    assert [str(result) for result in results] == [message, message]
    assert all(isinstance(r, adax.AdaxControlError) for r in results)
    assert heater._rooms[0]["targetTemperature"] == 5.0
    assert heater._write_task is None


def test_cancelled_caller_does_not_cancel_the_write(heater, session):
    async def scenario():
        first = asyncio.ensure_future(heater.set_room_target_temperature(1, 20, True))
        await asyncio.sleep(0)
        second = asyncio.ensure_future(heater.set_room_target_temperature(2, 21, True))
        await asyncio.sleep(0)
        first.cancel()
        return await asyncio.gather(first, second, return_exceptions=True)

    first, second = run(scenario())

    assert isinstance(first, asyncio.CancelledError)
    assert second is None
    assert len(session.requests) == 1


def test_rejected_room_raises_and_keeps_old_value(heater, session):
    session.responses = [
        FakeResponse(
            body={
                "rooms": [
                    {"id": 1, "status": "OK"},
                    {"id": 2, "status": "InvalidParams"},
                ]
            }
        )
    ]

    async def scenario():
        return await asyncio.gather(
            heater.set_room_target_temperature(1, 20, True),
            heater.set_room_target_temperature(2, 21, True),
            return_exceptions=True,
        )

    results = run(scenario())

    assert [str(result) for result in results] == [
        "Failed to set target temperature for rooms: 2 (InvalidParams)"
    ] * 2
    assert heater._rooms[0]["targetTemperature"] == 20.0
    assert heater._rooms[1]["targetTemperature"] == 5.0


def test_accepted_rooms_update_the_cache(heater, session):
    session.responses = [FakeResponse(body={"rooms": [{"id": 1, "status": "OK"}]})]

    run(heater.set_room_target_temperature(1, 20, True))

    assert heater._rooms[0]["targetTemperature"] == 20.0


@pytest.mark.parametrize("status", [402, 429])
def test_rate_limited_write_is_retried(heater, session, status):
    session.responses = [FakeResponse(status=status)]

    run(heater.set_room_target_temperature(1, 20, True))

    assert len(session.requests) == 2
    assert session.token_requests == 1
    assert heater._rooms[0]["targetTemperature"] == 20.0


def test_write_gives_up_when_rate_limited(heater, session):
    session.responses = [FakeResponse(status=402)] * 3

    with pytest.raises(adax.AdaxControlError, match="Rate limit exceeded"):
        run(heater.set_room_target_temperature(1, 20, True))

    assert len(session.requests) == 3


@pytest.mark.parametrize("status", [401, 403])
def test_write_retries_with_a_new_token(heater, session, status):
    session.responses = [FakeResponse(status=status)]

    run(heater.set_room_target_temperature(1, 20, True))

    assert len(session.requests) == 2
    assert session.token_requests == 2
    assert heater._rooms[0]["targetTemperature"] == 20.0


def test_no_access_raises_no_access_error(heater, session):
    session.responses = [
        FakeResponse(body={"rooms": [{"id": 1, "status": "NoAccess"}]})
    ]

    with pytest.raises(adax.AdaxNoAccessError, match=r"1 \(NoAccess\)"):
        run(heater.set_room_target_temperature(1, 20, True))
