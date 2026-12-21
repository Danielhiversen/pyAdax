"""Support for Adax wifi-enabled home heaters."""
import asyncio
import datetime
import json
import logging

import async_timeout
from aiohttp import ClientError

_LOGGER = logging.getLogger(__name__)

API_URL = "https://api-1.adax.no/client-api"
RATE_LIMIT_SECONDS = 30


class AdaxError(Exception):
    """Base exception for Adax errors."""


class RateLimitError(AdaxError):
    """Raised when the Adax API rate limit would be exceeded."""


class AdaxAuthError(AdaxError):
    """Raised when Adax rejects the account ID or password."""


class AdaxControlError(AdaxError):
    """Raised when setting the target temperature failed."""


class AdaxNoAccessError(AdaxControlError):
    """Raised when the credential may not control a room."""


class Adax:
    """Adax data handler."""

    def __init__(self, account_id, password, websession):
        """Init Adax data handler."""
        self._account_id = account_id
        self._password = password
        self.websession = websession
        self._access_token = None
        self._rooms = []
        self._energy = {}
        self._timeout = 10

        self._prev_request = datetime.datetime.utcnow() - datetime.timedelta(hours=2)
        self._write_future = None
        self._write_task = None
        self._write_id = 0
        self._pending_writes = {"rooms": []}

    async def get_rooms(self):
        """Get Adax rooms."""
        await self.update()
        return self._rooms

    async def update(self):
        """Update data."""
        if (
            datetime.datetime.utcnow() - self._prev_request
            < datetime.timedelta(seconds=RATE_LIMIT_SECONDS)
            or self._write_task is not None
        ):
            _LOGGER.debug("Skip update due to rate limit")
            return
        await self.fetch_rooms_info()

    async def set_room_target_temperature(self, room_id, temperature, heating_enabled):
        """Set target temperature of the room.

        Writes issued while a previous write is still pending are merged into
        a single request. All callers of the merged request get its outcome.

        Raises AdaxControlError if the request fails.
        """
        if self._write_task is not None:
            # Supersede the pending write; its rooms are kept in the new batch
            # and its callers keep waiting on the same future.
            self._write_task.cancel()
        if self._write_future is None or self._write_future.done():
            self._write_future = asyncio.get_running_loop().create_future()
        self._pending_writes["rooms"] = [
            room
            for room in self._pending_writes["rooms"]
            if not room.get("id") == room_id
        ]

        self._pending_writes["rooms"].append(
            {
                "id": room_id,
                "heatingEnabled": heating_enabled,
                "targetTemperature": str(int(temperature * 100)),
            }
        )

        self._write_id += 1
        future = self._write_future
        self._write_task = asyncio.ensure_future(
            self._write_set_room_target_temperature(
                {"rooms": list(self._pending_writes["rooms"])},
                self._write_id,
                future,
            )
        )
        # Shield the shared future, so cancelling one caller does not cancel
        # the write for the others.
        await asyncio.shield(future)

    async def _write_set_room_target_temperature(self, json_data, write_id, future):
        """Send the pending writes and resolve the future with the outcome."""
        try:
            await self._send_room_target_temperature(json_data)
        except asyncio.CancelledError:
            if write_id != self._write_id:
                # Superseded by a newer write, which resolves the future.
                raise
            self._finish_write(future, exception=None, cancelled=True)
            raise
        except AdaxControlError as err:
            self._finish_write(future, exception=err)
        except Exception as err:  # pylint: disable=broad-except
            control_err = AdaxControlError(f"Failed to set target temperature: {err}")
            control_err.__cause__ = err
            self._finish_write(future, exception=control_err)
        else:
            self._finish_write(future, exception=None)

    def _finish_write(self, future, exception, cancelled=False):
        """Reset the write state and resolve the future."""
        self._pending_writes = {"rooms": []}
        self._write_task = None
        if future.done():
            return
        if cancelled:
            future.cancel()
        elif exception is not None:
            future.set_exception(exception)
        else:
            future.set_result(None)

    async def _send_room_target_temperature(self, json_data):
        """Send a control request, respecting the rate limit."""
        now = datetime.datetime.utcnow()
        delay = max(
            1,
            (
                self._prev_request
                + datetime.timedelta(seconds=RATE_LIMIT_SECONDS)
                - now
            ).total_seconds(),
        )
        _LOGGER.debug("Delaying request %.1fs", delay)
        await asyncio.sleep(delay)

        resp = None
        for _ in range(3):
            try:
                resp = await self._request(
                    API_URL + "/rest/v1/control/", json_data=json_data, retry=1
                )
            except RateLimitError:
                await asyncio.sleep(RATE_LIMIT_SECONDS)
            else:
                break
        else:
            raise AdaxControlError(
                "Rate limit exceeded when setting target temperature"
            )

        if resp is None:
            raise AdaxControlError("Failed to set target temperature")

        failed = await _failed_rooms(resp)
        for room_i in self._rooms.copy():
            for room_j in json_data.get("rooms"):
                if room_i["id"] == room_j["id"] and room_j["id"] not in failed:
                    room_i["targetTemperature"] = (
                        float(room_j.get("targetTemperature", 0)) / 100.0
                    )
                    if room_j.get("heatingEnabled") is not None:
                        room_i["heatingEnabled"] = room_j["heatingEnabled"]
                    break

        if failed:
            error = (
                AdaxNoAccessError if "NoAccess" in failed.values() else AdaxControlError
            )
            raise error(
                "Failed to set target temperature for rooms: "
                + ", ".join(f"{room_id} ({status})" for room_id, status in failed.items())
            )

    async def fetch_rooms_info(self):
        """Get rooms info.

        Return the rooms, or None if no new data was received. get_rooms()
        keeps returning the rooms from the last successful fetch.
        """
        try:
            response = await self._request(API_URL + "/rest/v1/content/?withEnergy=1", retry=1)
        except RateLimitError:
            return None
        if response is None:
            return None
        json_data = await response.json()
        if not json_data or "rooms" not in json_data:
            _LOGGER.warning("No room data in the response from Adax")
            return None

        for room in json_data["rooms"]:
            for dev in json_data["devices"]:
                if dev["roomId"] == room["id"] and dev.get("energyWh") is not None:
                    room["energyWh"] = room.get("energyWh", 0) + dev["energyWh"]
            # Adax leaves these out or sends null when it has no value.
            for key in ("targetTemperature", "temperature"):
                value = room.get(key)
                room[key] = None if value is None else value / 100.0
        self._rooms = json_data["rooms"]
        return self._rooms

    async def fetch_energy_info(self):
        """Get the energy log of each room.

        Return the logs by room id, or None if no new data was received. The
        logs from the last successful fetch are kept. There is one request per
        room, so with several rooms this waits RATE_LIMIT_SECONDS between them.
        """
        room_energy = {}
        for room in self._rooms:
            room_id = room["id"]
            if room_energy:
                await asyncio.sleep(
                    max(
                        0,
                        (
                            self._prev_request
                            + datetime.timedelta(seconds=RATE_LIMIT_SECONDS)
                            - datetime.datetime.utcnow()
                        ).total_seconds()
                        # A little extra, as the loop clock and utcnow() differ.
                        + 0.1,
                    )
                )
            json_data = await self.fetch_room_energy_log(room_id)
            if json_data is None:
                return None
            room_energy[room_id] = json_data
        self._energy = room_energy
        return self._energy

    async def fetch_room_energy_log(self, room_id):
        """Get the energy log of one room.

        Return the log, or None if no data was received. Adax returns
        {"fromTime", "toTime", "points": [{"fromTime", "toTime", "energyWh"}]},
        with times in milliseconds since the epoch. The last point can cover
        a period that has not ended yet.
        """
        try:
            response = await self._request(
                f"{API_URL}/rest/v1/energy_log/{room_id}", retry=1
            )
        except RateLimitError:
            return None
        if response is None:
            return None
        json_data = await response.json()
        if json_data is None:
            _LOGGER.warning("No energy data in the response from Adax")
            return None
        return json_data


    async def _request(self, url, json_data=None, retry=0):
        if (
            datetime.datetime.utcnow() - self._prev_request
            < datetime.timedelta(seconds=RATE_LIMIT_SECONDS)
        ):
            _LOGGER.warning("Max 1 request per %s seconds", RATE_LIMIT_SECONDS)
            raise RateLimitError("Max 1 request per %s seconds", RATE_LIMIT_SECONDS)
        return await self._send_request(url, json_data, retry)

    async def _send_request(self, url, json_data, retry):
        """Send a request, and retry it right away if it fails.

        The retries skip the rate limit check in _request, which would
        otherwise always refuse them.
        """
        self._prev_request = datetime.datetime.utcnow()
        _LOGGER.debug("Request %s %s, %s", url, retry, json_data)
        if self._access_token is None:
            self._access_token = await get_adax_token(
                self.websession,
                self._account_id,
                self._password,
                raise_on_auth_error=True,
            )
            if self._access_token is None:
                return None

        headers = {"Authorization": f"Bearer {self._access_token}"}
        try:
            async with async_timeout.timeout(self._timeout):
                if json_data:
                    response = await self.websession.post(
                        url, json=json_data, headers=headers
                    )
                else:
                    response = await self.websession.get(url, headers=headers)

            if response.status in (402, 429):
                # Adax answers 402 when the request limit is exceeded.
                _LOGGER.warning("Too many requests")
                raise RateLimitError("Too many requests")
            if response.status != 200:
                self._access_token = None
                if response.status == 401 and retry == 0:
                    # Also refused with a new token, so the credential is invalid.
                    raise AdaxAuthError("Adax rejected the credential")
                if retry > 0:
                    return await self._send_request(url, json_data, retry - 1)
                _LOGGER.error(
                    "Error connecting to Adax, response: %s %s",
                    response.status,
                    response.reason,
                )
                return None
        except ClientError as err:
            self._access_token = None
            if retry > 0 and "429" not in str(err):
                return await self._send_request(url, json_data, retry - 1)
            _LOGGER.error("Error connecting to Adax: %s ", err, exc_info=True)
            raise
        except asyncio.TimeoutError:
            self._access_token = None
            if retry > 0:
                return await self._send_request(url, json_data, retry - 1)
            _LOGGER.error("Timed out when connecting to Adax")
            raise
        self._prev_request = datetime.datetime.utcnow()
        return response


async def _failed_rooms(response):
    """Return the status of each room the control response did not accept.

    A 200 response lists a status per room. A body without that list is
    treated as all rooms accepted.
    """
    try:
        body = await response.json()
    except (ClientError, ValueError):
        return {}
    if not isinstance(body, dict):
        return {}
    return {
        room.get("id"): room.get("status")
        for room in body.get("rooms") or []
        if room.get("status") != "OK"
    }


async def get_adax_token(
    websession, account_id, password, retry=3, timeout=10, raise_on_auth_error=False
):
    """Get token for Adax.

    Return None if no token was received. With raise_on_auth_error, raise
    AdaxAuthError if Adax rejects the account ID or password.
    """
    try:
        async with async_timeout.timeout(timeout):
            response = await websession.post(
                f"{API_URL}/auth/token",
                headers={
                    "Content-type": "application/x-www-form-urlencoded",
                    "Accept": "application/json",
                },
                data={
                    "grant_type": "password",
                    "username": account_id,
                    "password": password,
                },
            )
    except ClientError as err:
        if retry > 0:
            return await get_adax_token(
                websession,
                account_id,
                password,
                retry=retry - 1,
                raise_on_auth_error=raise_on_auth_error,
            )
        _LOGGER.error("Error getting token Adax: %s ", err, exc_info=True)
        return None
    except asyncio.TimeoutError:
        if retry > 0:
            return await get_adax_token(
                websession,
                account_id,
                password,
                retry=retry - 1,
                raise_on_auth_error=raise_on_auth_error,
            )
        _LOGGER.error("Timed out when connecting to Adax for token")
        return None
    if raise_on_auth_error and response.status in (400, 401):
        raise AdaxAuthError("Adax rejected the account ID or password")
    if response.status != 200:
        _LOGGER.error(
            "Adax: Failed to login to retrieve token: %s %s",
            response.status,
            response.reason,
        )
        return None
    token_data = json.loads(await response.text())
    return token_data.get("access_token")
