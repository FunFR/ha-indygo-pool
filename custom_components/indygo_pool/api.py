"""Indygo Pool API Client.

Uses the official OAuth2 REST API (same as the Android app) instead of
web scraping.  Authentication is done via ``/oauth2/token`` with the
*resource-owner password* grant, and every subsequent call carries a
Bearer token.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import logging
import time
from http import HTTPStatus
from typing import Any, cast

import aiohttp

from .const import (
    LOGGER,
    PROGRAM_TYPE_FILTRATION,
    SINGLE_SPEED_DEFAULT_SEQUENCE,
    VARIABLE_SPEED_DEFAULT_SEQUENCE,
    VERSION,
)
from .device_program import build_device_program, module_speed_keys
from .models import IndygoPoolData
from .parser import IndygoParser

BASE_URL = "https://myindygo.com"

# Manual command actions, as sent by the MyIndygo app.
MANUAL_ACTION_STOP = 1
MANUAL_ACTION_BOOST = 3

# Identify this client honestly on every request.  Without it aiohttp sends its
# own default ("Python/3.x aiohttp/3.x"), which tells MyIndygo nothing except
# that an unidentified script is talking to them.  A named client can be
# recognised, contacted and rate-limited on its own terms; it also avoids ever
# passing for the vendor's own app, which sending their user agent would do.
USER_AGENT = f"ha-indygo-pool/{VERSION} (+https://github.com/FunFR/ha-indygo-pool)"

# OAuth2 client credentials of the MyIndygo app (production).
_OAUTH2_CLIENT_ID = "5d1c5bb0b4acd1c748988085"
_OAUTH2_CLIENT_SECRET = "LUowRAajRhZb6NZYqVCFkaLC"
_OAUTH2_BASIC = base64.b64encode(
    f"{_OAUTH2_CLIENT_ID}:{_OAUTH2_CLIENT_SECRET}".encode()
).decode()

# Safety margin before considering the token expired (seconds).
_TOKEN_EXPIRY_MARGIN = 300


class IndygoPoolApiClientError(Exception):
    """Exception to indicate a general API error."""


class IndygoPoolApiClientAuthenticationError(IndygoPoolApiClientError):
    """Exception to indicate an authentication error."""


class IndygoPoolApiClientCommunicationError(IndygoPoolApiClientError):
    """Exception to indicate a communication error."""


class IndygoPoolApiClient:
    """Indygo Pool API Client."""

    def __init__(
        self,
        email: str,
        password: str,
        pool_id: str,
        session: aiohttp.ClientSession,
    ) -> None:
        """Initialize Indygo Pool API Client."""
        self._email = email
        self._password = password
        self._pool_id = pool_id
        self._session = session
        self._parser = IndygoParser()

        # OAuth2 state
        self._token: str | None = None
        self._token_expiry: float = 0

        # Cached hardware identifiers (populated on first data fetch).
        self._pool_address: str | None = None
        self._device_short_id: str | None = None
        self._relay_id: str | None = None
        self._hardware_resolved = False

        # Cached rich data
        self._data: IndygoPoolData | None = None

    # ------------------------------------------------------------------
    # Authentication
    # ------------------------------------------------------------------

    async def async_login(self) -> None:
        """Obtain a Bearer token via OAuth2 resource-owner password grant."""
        try:
            async with self._session.post(
                f"{BASE_URL}/oauth2/token",
                headers={
                    "Authorization": f"Basic {_OAUTH2_BASIC}",
                    "User-Agent": USER_AGENT,
                },
                json={
                    "grant_type": "password",
                    "username": self._email,
                    "password": self._password,
                    "scope": "*",
                },
            ) as resp:
                if resp.status in (
                    HTTPStatus.UNAUTHORIZED,
                    HTTPStatus.FORBIDDEN,
                ):
                    raise IndygoPoolApiClientAuthenticationError(
                        f"Login failed: {resp.status}"
                    )
                if resp.status != HTTPStatus.OK:
                    text = await resp.text()
                    raise IndygoPoolApiClientCommunicationError(
                        f"Token request failed: {resp.status} - {text}"
                    )
                data = await resp.json()

            if "access_token" not in data:
                raise IndygoPoolApiClientAuthenticationError(
                    f"No access_token in response: {data}"
                )

            self._token = f"{data['token_type']} {data['access_token']}"
            self._token_expiry = time.monotonic() + data.get("expires_in", 3600)
            LOGGER.debug(
                "OAuth2 login successful, token expires in %ss",
                data.get("expires_in"),
            )

        except aiohttp.ClientError as exc:
            raise IndygoPoolApiClientCommunicationError(
                f"Error during login: {exc}"
            ) from exc

    def _token_is_valid(self) -> bool:
        """Return True if the current token is still usable."""
        return (
            self._token is not None
            and time.monotonic() < self._token_expiry - _TOKEN_EXPIRY_MARGIN
        )

    async def _ensure_token(self) -> None:
        """Ensure we have a valid token, refreshing if needed."""
        if not self._token_is_valid():
            await self.async_login()

    # ------------------------------------------------------------------
    # Generic HTTP helper
    # ------------------------------------------------------------------

    async def _request(
        self,
        method: str,
        url: str,
        *,
        headers: dict | None = None,
        data: str | None = None,
        json_body: dict | None = None,
        return_json: bool = False,
        retry_auth: bool = True,
    ) -> dict | str:
        """Perform an authenticated HTTP request.

        Automatically adds the Bearer token and retries once on 401/403.
        """
        await self._ensure_token()
        assert self._token is not None  # set by _ensure_token above

        request_headers: dict[str, str] = {
            "Authorization": self._token,
            "Accept": "version=2.7",
            "User-Agent": USER_AGENT,
        }
        if headers:
            request_headers.update(headers)

        try:
            LOGGER.debug("--- REQUEST: %s %s ---", method, url)
            async with self._session.request(
                method,
                url,
                headers=request_headers,
                data=data,
                json=json_body,
            ) as response:
                if response.status in (
                    HTTPStatus.UNAUTHORIZED,
                    HTTPStatus.FORBIDDEN,
                ):
                    if retry_auth:
                        LOGGER.debug("Token expired, re-authenticating...")
                        await self.async_login()
                        return await self._request(
                            method,
                            url,
                            headers=headers,
                            data=data,
                            json_body=json_body,
                            return_json=return_json,
                            retry_auth=False,
                        )
                    raise IndygoPoolApiClientAuthenticationError(
                        f"Authentication failed: {response.status}"
                    )

                if response.status != HTTPStatus.OK:
                    try:
                        text = await response.text()
                    except Exception:
                        text = "<could not read response>"
                    LOGGER.error(
                        "API %s %s failed: %s - %s",
                        method,
                        url,
                        response.status,
                        text,
                    )
                    raise IndygoPoolApiClientCommunicationError(
                        f"Request failed: {response.status}"
                    )

                if return_json:
                    return await response.json()
                return await response.text()

        except aiohttp.ClientError as exc:
            raise IndygoPoolApiClientCommunicationError(
                f"Error communicating with API: {exc}"
            ) from exc

    async def _request_json(
        self,
        method: str,
        url: str,
        *,
        headers: dict | None = None,
        json_body: dict | None = None,
    ) -> dict:
        """Perform a request and return the parsed JSON body as a dict."""
        return cast(
            dict,
            await self._request(
                method,
                url,
                headers=headers,
                json_body=json_body,
                return_json=True,
            ),
        )

    # ------------------------------------------------------------------
    # API data helpers
    # ------------------------------------------------------------------

    async def _api_call(self, method: str, path: str, body: dict | None = None) -> dict:
        """Perform an API call and return JSON."""
        return await self._request_json(
            method, f"{BASE_URL}{path}", json_body=body or {}
        )

    async def _api_post(self, path: str, body: dict | None = None) -> dict:
        """POST to ``BASE_URL + path`` and return JSON."""
        return await self._api_call("POST", path, body)

    async def _api_put(self, path: str, body: dict) -> dict:
        """PUT to ``BASE_URL + path`` and return JSON."""
        return await self._api_call("PUT", path, body)

    # ------------------------------------------------------------------
    # Data fetching  (replaces HTML scraping)
    # ------------------------------------------------------------------

    async def _fetch_modules_metadata(self) -> list[dict]:
        """Fetch modules list via /api/getUserWithHisModules."""
        data = await self._api_post("/api/getUserWithHisModules")
        return data.get("modules", [])

    async def _fetch_module_with_programs(self, module_id: str) -> dict:
        """Fetch a module document carrying its programs and outputs."""
        return await self._api_post(
            "/api/getModuleWithHisPrograms", {"module": module_id}
        )

    async def _fetch_module_inputs(self, module_id: str) -> list[dict]:
        """Fetch the inputs (wired sensors) of a specific module."""
        return cast(
            list[dict], await self._api_post("/api/getModuleInputs", {"id": module_id})
        )

    async def _fetch_pool_status(self) -> dict:
        """Fetch pool status and the modules attached to the pool."""
        return await self._api_post(
            "/api/getPoolStatus",
            {"id": self._pool_id, "attributesToPopulate": ["modules"]},
        )

    async def _complete_pool_only_module(self, module: dict) -> bool:
        """Add the programs, outputs and inputs the pool's list leaves out.

        Returns False when the account may not read the module: this must not
        pass for invalid credentials and ask the user to sign in again.
        """
        module_id = str(module["id"])
        try:
            details = await self._fetch_module_with_programs(module_id)
            module["inputs"] = await self._fetch_module_inputs(module_id)
        except IndygoPoolApiClientAuthenticationError:
            LOGGER.debug("Module %s is not readable by this account", module_id)
            return False
        module["programs"] = details.get("programs") or []
        module["outputs"] = details.get("outputs") or []
        return True

    async def _attach_programs(self, module: dict) -> None:
        """Attach its programs to a module listed by the user."""
        if module_id := module.get("id"):
            details = await self._fetch_module_with_programs(str(module_id))
            if programs := details.get("programs"):
                module["programs"] = programs

    @staticmethod
    def _module_kind(module: dict) -> str:
        """Return the type without its variant: lr-pc-vs2 and lr-pc are alike."""
        return "-".join(str(module.get("type", "")).split("-")[:2])

    async def _collect_modules(
        self, user_modules: list[dict], pool_modules: list[dict]
    ) -> list[dict]:
        """Return the detailed modules of the pool.

        The user's list may hold the gateway only, or the modules of several
        pools. Commands are addressed to the first gateway and Pool Command
        found, so a module of the same kind as one of the pool's is left out.
        """
        user_ids = {m.get("id") for m in user_modules}
        pool_ids = {m["id"] for m in pool_modules}
        pool_kinds = {self._module_kind(m) for m in pool_modules}

        modules = [
            m
            for m in user_modules
            if m.get("id") in pool_ids or self._module_kind(m) not in pool_kinds
        ]
        await asyncio.gather(*[self._attach_programs(m) for m in modules])

        pool_only = [m for m in pool_modules if m["id"] not in user_ids]
        readable = await asyncio.gather(
            *[self._complete_pool_only_module(m) for m in pool_only]
        )
        return modules + [m for m, ok in zip(pool_only, readable, strict=True) if ok]

    async def _fetch_device_status(self) -> dict:
        """Fetch live device status via /v1/module (pump circuits, sensorState).

        Some hardware returns 408 — callers must handle
        IndygoPoolApiClientCommunicationError.
        """
        url = (
            f"{BASE_URL}/v1/module/{self._pool_address}/status/{self._device_short_id}"
        )
        return await self._request_json(
            "GET",
            url,
            headers={"x-requested-with": "XMLHttpRequest"},
        )

    async def _resolve_hardware_ids(self, modules: list[dict]) -> None:
        """Resolve pool_address, device_short_id and relay_id from modules.

        No lr-pc/ipx module (e.g. LR-MB gateway + Pool Guard² only) means
        nothing to control, but root sensors still work — degrade instead
        of failing setup.
        """
        if self._hardware_resolved:
            return

        pool_address, device_short_id, relay_id = self._parser.resolve_hardware_ids(
            modules
        )

        if not pool_address or not device_short_id or not relay_id:
            LOGGER.warning(
                "No lr-pc/ipx module found in %d modules — falling back to "
                "sensor-only mode (no filtration/relay control available).",
                len(modules),
            )
            self._hardware_resolved = True
            return

        self._pool_address = pool_address
        self._device_short_id = device_short_id
        self._relay_id = relay_id
        self._hardware_resolved = True

    async def async_get_data(self) -> IndygoPoolData:
        """Get data from the API."""
        # 1. Fetch pool status (works for all hardware)
        status_data = await self._fetch_pool_status()

        # 2. Fetch modules metadata (needed for hardware IDs and programs)
        modules = await self._collect_modules(
            await self._fetch_modules_metadata(),
            [
                module
                for module in status_data.get("modules") or []
                if isinstance(module, dict) and module.get("id")
            ],
        )

        # 3. Resolve hardware identifiers once
        await self._resolve_hardware_ids(modules)

        # 4. Merge pump circuit data from device endpoint when available.
        # Some hardware returns 408 — skip gracefully in that case. Sensor-only
        # hardware has no pool_address/device_short_id to query at all.
        if self._pool_address and self._device_short_id:
            try:
                device_status = await self._fetch_device_status()
                for key in ("pool", "sensorState", "dialogTimeStamp"):
                    if key in device_status:
                        status_data[key] = device_status[key]
            except IndygoPoolApiClientCommunicationError:
                LOGGER.debug(
                    "Device status endpoint unavailable for %s — pump circuits skipped",
                    self._pool_address,
                )

        # 5. Merge modules metadata into the status data
        status_data["modules"] = modules

        # 6. Fetch IPX module data if present
        ipx_module = next(
            (m for m in modules if str(m.get("type", "")).startswith("ipx")),
            None,
        )
        if ipx_module:
            status_data["ipx_module"] = ipx_module

        # 7. Parse into structured data
        self._data = self._parser.parse_data(
            status_data,
            self._pool_id,
            self._pool_address,
            self._relay_id,
        )
        return self._data

    # ------------------------------------------------------------------
    # Program mode control
    # ------------------------------------------------------------------

    @staticmethod
    def _is_target_program(program: dict, target: dict) -> bool:
        """Return True when ``program`` is the one being updated.

        Matches on the program ``id`` when available, and falls back to the
        program ``index`` — some payloads carry no identifier.
        """
        target_id = target.get("id")
        if target_id is not None:
            return program.get("id") == target_id

        target_index = target.get("index")
        return target_index is not None and program.get("index") == target_index

    async def async_set_program_mode(
        self, module_id: str, full_program_data: dict, mode: int
    ) -> None:
        """Set the mode (Off/On/Auto) of a single module program."""
        await self.async_update_program_characteristics(
            module_id, full_program_data, mode=mode
        )

    def _log_device_frame(self, module_id: str, program: dict) -> None:
        """Log the frame the vendor app would send to the module (never sent).

        Lets a reporter's debug log be compared with the program actually
        pushed, until the app format is validated on real hardware.
        """
        module = self._data.modules.get(module_id) if self._data else None
        if module is None or not LOGGER.isEnabledFor(logging.DEBUG):
            return
        try:
            frame = build_device_program(
                program,
                frost_free_enabled=bool(module.raw_data.get("isFrostFreeEnabled")),
                default_speed_sequence=(
                    VARIABLE_SPEED_DEFAULT_SEQUENCE
                    if module.has_variable_speed
                    else SINGLE_SPEED_DEFAULT_SEQUENCE
                ),
            )
        except (KeyError, TypeError, ValueError) as exc:
            LOGGER.debug("No vendor app frame for program: %s", exc)
            return
        LOGGER.debug("Vendor app frame for program (not sent): %s", frame)

    @staticmethod
    def _with_module_speed_keys(programs: list[dict]) -> list[dict]:
        """Copy the programs, adding the speed keys the module reads.

        The module stores speeds under ``spPg``, ``spON``, ``spFF`` and
        ``spSeq``, which the cloud documents do not carry.
        """
        pushed = copy.deepcopy(programs)
        for program in pushed:
            chars = program.get("programCharacteristics", {})
            if chars.get("programType") == PROGRAM_TYPE_FILTRATION:
                chars.update(module_speed_keys(chars))
        return pushed

    async def async_update_program_characteristics(
        self, module_id: str, full_program_data: dict, **changes: Any
    ) -> None:
        """Update fields of a single program's programCharacteristics.

        Sends the FULL program list back (like the vendor apps) to avoid
        corrupting the device configuration.  Only the targeted program has
        its characteristics changed: every other program is sent back as is,
        which is what the vendor apps do.
        """
        program_copy = copy.deepcopy(full_program_data)

        if "programCharacteristics" not in program_copy:
            raise IndygoPoolApiClientError(
                "Invalid program data: missing programCharacteristics"
            )
        program_copy["programCharacteristics"].update(changes)
        program_copy["dataChanged"] = True

        # Collect all programs for this module
        module_programs = []
        if self._data and module_id in self._data.modules:
            module_programs = self._data.modules[module_id].programs

        # Build the full programs list with the updated target program
        updated_programs = []
        program_found = False
        for prog in module_programs:
            if self._is_target_program(prog, program_copy):
                updated_programs.append(program_copy)
                program_found = True
            else:
                prog_copy = copy.deepcopy(prog)
                prog_copy["dataChanged"] = True
                updated_programs.append(prog_copy)

        if not program_found:
            updated_programs.append(program_copy)

        LOGGER.debug(
            "Setting %s on program %s of module %s. Sending %d programs.",
            changes,
            program_copy.get("id") or program_copy.get("index"),
            module_id,
            len(updated_programs),
        )

        self._log_device_frame(module_id, program_copy)

        try:
            # 1. Update programs in cloud database
            await self._api_put(
                "/api/updatePrograms",
                {"module": module_id, "programs": updated_programs},
            )

            # 2. Push programs to device via cloud→gateway→LoRa relay
            if self._pool_address and self._device_short_id:
                url = (
                    f"/api/module/{self._pool_address}/programs/{self._device_short_id}"
                )
                answer = await self._api_post(
                    url, {"programs": self._with_module_speed_keys(updated_programs)}
                )
                # The vendor app treats any ``error`` key as a failed write and
                # only reports the programs as sent once the module got them.
                if isinstance(answer, dict) and "error" in answer:
                    raise IndygoPoolApiClientError(
                        f"Module rejected the programs: {answer['error']}"
                    )

            # 3. Report data sent (program ids only, like the vendor app)
            await self._api_post("/api/reportModuleDatasSent", {"module": module_id})
            await self._api_post(
                "/api/reportProgramsDatasSent",
                {
                    "module": module_id,
                    "programs": [p["id"] for p in updated_programs if p.get("id")],
                },
            )

            # 4. LoRaWAN sync for V2 modules
            if (
                self._data
                and module_id in self._data.modules
                and self._data.modules[module_id].raw_data.get("typeIsLoraWanV2", False)
            ):
                await self.async_synchronize_lorawan(
                    module_id, send_program=True, send_command=True
                )

        except IndygoPoolApiClientError as exc:
            LOGGER.error("Failed to update program: %s", exc)
            raise

    # ------------------------------------------------------------------
    # Manual commands  (filtration boost)
    # ------------------------------------------------------------------

    async def async_start_boost(
        self, index: int, hours: int, speed: int | None = None
    ) -> None:
        """Run the filtration line ``index`` for ``hours`` whatever its program.

        ``speed`` only applies to variable-speed pumps.
        """
        command: dict[str, Any] = {
            "time": f"{hours:02d}:00",
            "action": MANUAL_ACTION_BOOST,
        }
        if speed is not None:
            command["speed"] = speed
        await self._send_line_command(index, command)

    async def async_stop_boost(self, index: int) -> None:
        """Stop a running boost on the filtration line ``index``."""
        await self._send_line_command(index, {"action": MANUAL_ACTION_STOP})

    async def _send_line_command(self, index: int, command: dict[str, Any]) -> None:
        """Send a manual command to a Pool Command line.

        Same route as the MyIndygo app: the cloud relays
        it to the Pool Command through the gateway.
        """
        if not (self._pool_address and self._device_short_id):
            raise IndygoPoolApiClientError("Missing gateway or device id")

        payload = {"pool": {"index": index, **command}}
        LOGGER.debug("Sending manual command: %s", payload)
        await self._api_post(
            f"/api/module/{self._pool_address}/manual/{self._device_short_id}",
            payload,
        )

    # ------------------------------------------------------------------
    # IPX output settings  (electrolyser)
    # ------------------------------------------------------------------

    async def async_set_ipx_data(self, output_id: str, settings: dict) -> None:
        """Change settings of an IPX output, the way the MyIndygo app does.

        The app sends one setting per call (``electrolyzerMode``,
        ``percentageSetpoint`` or ``boostCommand``).
        """
        LOGGER.debug("Sending IPX settings to output %s: %s", output_id, settings)
        answer = await self._api_post(
            f"/api/outputs/{output_id}/ipxData", {"ipxData": settings}
        )
        if isinstance(answer, dict) and "error" in answer:
            raise IndygoPoolApiClientError(
                f"IPX output rejected the settings: {answer['error']}"
            )

    async def async_synchronize_lorawan(
        self, module_id: str, send_program: bool = True, send_command: bool = True
    ) -> None:
        """Trigger a LoRaWAN synchronization."""
        payload = {
            "moduleId": module_id,
            "sendProgram": send_program,
            "sendCommand": send_command,
        }
        LOGGER.debug("Triggering LoRaWAN sync: %s", payload)
        try:
            await self._api_post("/modules/sendDataViaLoRaWAN", payload)
        except IndygoPoolApiClientError as exc:
            LOGGER.error("LoRaWAN sync failed: %s", exc)
