"""Tests for the Indygo Pool API Client."""

import json
import os
from unittest.mock import patch

import aiohttp
import pytest
from dotenv import load_dotenv

try:
    from aioresponses import CallbackResult, aioresponses
except ImportError:
    aioresponses = None

from yarl import URL

from custom_components.indygo_pool.api import (
    BASE_URL,
    USER_AGENT,
    IndygoPoolApiClient,
    IndygoPoolApiClientAuthenticationError,
    IndygoPoolApiClientCommunicationError,
    IndygoPoolApiClientError,
)
from custom_components.indygo_pool.models import IndygoModuleData, IndygoPoolData
from custom_components.indygo_pool.parser import INPUT_SENSOR_TYPE_PH

load_dotenv()


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

TEST_POOL_ID = "12345"
TEST_MODULE_ID = "mod_123"
TEST_RELAY_ID = "relay_123"
TEST_POOL_ADDRESS = "pool_123"
TEST_SERIAL = "SERIAL_ABC"
TEST_SENSOR_ONLY_TEMP = 31.19

TOKEN_RESPONSE = {
    "access_token": "fake_access_token",
    "token_type": "Bearer",
    "expires_in": 3600,
}

MODULES_RESPONSE = {
    "modules": [
        {
            "id": TEST_MODULE_ID,
            "type": "lr-pc",
            "serialNumber": TEST_SERIAL,
            "name": "Pump-ABC",
            "relay": TEST_RELAY_ID,
        },
        {
            "id": "gw_1",
            "type": "lr-mb-10",
            "serialNumber": TEST_POOL_ADDRESS,
            "name": "Gateway",
        },
    ],
}


def _make_client(session: aiohttp.ClientSession) -> IndygoPoolApiClient:
    """Create a pre-authenticated client."""
    client = IndygoPoolApiClient("test@example.com", "pass", TEST_POOL_ID, session)
    client._token = "Bearer fake_access_token"
    client._token_expiry = 9999999999  # far future
    return client


def _verify_request_payload(mock_obj, method: str, url: str, expected_data: dict):
    """Verify API request payload."""
    key = (method, URL(url))
    assert key in mock_obj.requests
    req = mock_obj.requests[key][0]
    if req.kwargs.get("data"):
        payload = json.loads(req.kwargs["data"])
    else:
        payload = req.kwargs.get("json", {})
    for field, value in expected_data.items():
        if "." in field:
            parts = field.split(".")
            actual = payload
            for part in parts:
                actual = actual[int(part)] if part.isdigit() else actual[part]
            assert actual == value
        else:
            assert payload[field] == value


# ---------------------------------------------------------------------------
# Integration test (real API)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_api_client_authentication():
    """Test API client with real credentials from .env."""
    email = os.getenv("email")
    password = os.getenv("password")
    pool_id = os.getenv("pool_id")

    if not email or not password or not pool_id:
        pytest.skip("Credentials not provided in .env")

    async with aiohttp.ClientSession() as session:
        client = IndygoPoolApiClient(email, password, pool_id, session)
        data = await client.async_get_data()
        assert data is not None
        assert isinstance(data, IndygoPoolData)
        assert data.pool_id == pool_id

        # At least one module must be present
        assert len(data.modules) > 0

        # Filtration module checks
        filt_modules = [
            m for m in data.modules.values() if m.filtration_program is not None
        ]
        if filt_modules:
            filt_mod = filt_modules[0]
            assert "temperature" in filt_mod.sensors, (
                "Filtration module missing temperature"
            )
            # pool_status populated when /v1/module is reachable
            assert "0" in filt_mod.pool_status, (
                "Filtration module missing pool_status"
                " — /v1/module fallback may have failed"
            )
            assert "filtration_remaining_time" in filt_mod.sensors


# ---------------------------------------------------------------------------
# Login tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_login_success():
    """Test successful OAuth2 login."""
    if aioresponses is None:
        pytest.skip("aioresponses not installed")

    with aioresponses() as m:
        m.post(f"{BASE_URL}/oauth2/token", payload=TOKEN_RESPONSE)

        async with aiohttp.ClientSession() as session:
            client = IndygoPoolApiClient(
                "test@example.com", "pass", TEST_POOL_ID, session
            )
            await client.async_login()
            assert client._token == "Bearer fake_access_token"


@pytest.mark.asyncio
async def test_login_sends_user_agent():
    """The token request identifies this client rather than aiohttp."""
    if aioresponses is None:
        pytest.skip("aioresponses not installed")

    with aioresponses() as m:
        m.post(f"{BASE_URL}/oauth2/token", payload=TOKEN_RESPONSE)

        async with aiohttp.ClientSession() as session:
            client = IndygoPoolApiClient(
                "test@example.com", "pass", TEST_POOL_ID, session
            )
            await client.async_login()

        req = m.requests[("POST", URL(f"{BASE_URL}/oauth2/token"))][0]
        assert req.kwargs["headers"]["User-Agent"] == USER_AGENT


@pytest.mark.asyncio
async def test_authenticated_request_sends_user_agent():
    """Every authenticated call carries the same identification."""
    if aioresponses is None:
        pytest.skip("aioresponses not installed")

    with aioresponses() as m:
        m.post(f"{BASE_URL}/api/getPoolStatus", payload={})

        async with aiohttp.ClientSession() as session:
            client = _make_client(session)
            await client._fetch_pool_status()

        req = m.requests[("POST", URL(f"{BASE_URL}/api/getPoolStatus"))][0]
        assert req.kwargs["headers"]["User-Agent"] == USER_AGENT


def test_user_agent_names_the_project_and_its_version():
    """The header stays honest: our name, our version, our repository."""
    assert USER_AGENT.startswith("ha-indygo-pool/")
    assert "github.com/FunFR/ha-indygo-pool" in USER_AGENT
    assert "aiohttp" not in USER_AGENT
    assert "okhttp" not in USER_AGENT


@pytest.mark.asyncio
async def test_login_failure():
    """Test failed OAuth2 login."""
    if aioresponses is None:
        pytest.skip("aioresponses not installed")

    with aioresponses() as m:
        m.post(f"{BASE_URL}/oauth2/token", status=401)

        async with aiohttp.ClientSession() as session:
            client = IndygoPoolApiClient(
                "test@example.com", "pass", TEST_POOL_ID, session
            )
            with pytest.raises(IndygoPoolApiClientAuthenticationError):
                await client.async_login()


# ---------------------------------------------------------------------------
# Data fetching tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_data_success():
    """Test successful data retrieval via API."""
    if aioresponses is None:
        pytest.skip("aioresponses not installed")

    with aioresponses() as m:
        # Mock modules metadata
        m.post(f"{BASE_URL}/api/getUserWithHisModules", payload=MODULES_RESPONSE)
        # Mock programs for each module (LRPC has filtration program)
        m.post(
            f"{BASE_URL}/api/getModuleWithHisPrograms",
            payload={
                "programs": [{"programCharacteristics": {"programType": 4, "mode": 2}}]
            },
        )
        m.post(
            f"{BASE_URL}/api/getModuleWithHisPrograms",
            payload={"programs": []},
        )
        # Mock status data
        m.post(
            f"{BASE_URL}/api/getPoolStatus",
            payload={"temperature": {"date": "2023-01-01T12:00:00Z", "value": 25.5}},
        )

        async with aiohttp.ClientSession() as session:
            client = _make_client(session)
            data = await client.async_get_data()

            assert data is not None
            assert isinstance(data, IndygoPoolData)
            assert data.pool_id == TEST_POOL_ID
            assert data.address == TEST_POOL_ADDRESS
            assert data.relay_id == TEST_RELAY_ID


@pytest.mark.asyncio
async def test_get_data_communication_error():
    """Test communication error during data retrieval."""
    if aioresponses is None:
        pytest.skip("aioresponses not installed")

    with aioresponses() as m:
        m.post(f"{BASE_URL}/api/getUserWithHisModules", status=500)

        async with aiohttp.ClientSession() as session:
            client = _make_client(session)
            with pytest.raises(IndygoPoolApiClientCommunicationError):
                await client.async_get_data()


@pytest.mark.asyncio
async def test_get_data_resolves_hardware_ids_once():
    """Test that hardware IDs are resolved once and cached."""
    if aioresponses is None:
        pytest.skip("aioresponses not installed")

    with aioresponses() as m:
        # First call
        m.post(f"{BASE_URL}/api/getUserWithHisModules", payload=MODULES_RESPONSE)
        m.post(f"{BASE_URL}/api/getModuleWithHisPrograms", payload={"programs": []})
        m.post(f"{BASE_URL}/api/getModuleWithHisPrograms", payload={"programs": []})
        m.post(f"{BASE_URL}/api/getPoolStatus", payload={})
        # Second call
        m.post(f"{BASE_URL}/api/getUserWithHisModules", payload=MODULES_RESPONSE)
        m.post(f"{BASE_URL}/api/getModuleWithHisPrograms", payload={"programs": []})
        m.post(f"{BASE_URL}/api/getModuleWithHisPrograms", payload={"programs": []})
        m.post(f"{BASE_URL}/api/getPoolStatus", payload={})

        async with aiohttp.ClientSession() as session:
            client = _make_client(session)

            await client.async_get_data()
            assert client._pool_address == TEST_POOL_ADDRESS

            # Second call should use cached IDs
            with patch.object(client._parser, "resolve_hardware_ids") as mock_resolve:
                await client.async_get_data()
                mock_resolve.assert_not_called()


# ---------------------------------------------------------------------------
# Filtration mode tests
# ---------------------------------------------------------------------------

FILT_PROGRAM = {
    "id": "prog_1",
    "programCharacteristics": {"mode": 0, "programType": 4},
}


def _mock_filtration_endpoints(m):
    """Mock all endpoints used by async_set_program_mode."""
    m.put(f"{BASE_URL}/api/updatePrograms", payload={"status": "ok"})
    m.post(
        f"{BASE_URL}/api/module/{TEST_POOL_ADDRESS}/programs/ABC",
        payload={"status": "ok"},
    )
    m.post(
        f"{BASE_URL}/api/reportModuleDatasSent",
        payload={"status": "ok"},
    )
    m.post(
        f"{BASE_URL}/api/reportProgramsDatasSent",
        payload={"status": "ok"},
    )


@pytest.mark.asyncio
async def test_set_filtration_mode():
    """Test setting filtration mode to Auto."""
    if aioresponses is None:
        pytest.skip("aioresponses not installed")

    expected_mode = 2

    with aioresponses() as m:
        _mock_filtration_endpoints(m)

        async with aiohttp.ClientSession() as session:
            client = _make_client(session)
            client._pool_address = TEST_POOL_ADDRESS
            client._device_short_id = "ABC"
            # Set up module data so programs are found
            client._data = IndygoPoolData(pool_id=TEST_POOL_ID)
            client._data.modules[TEST_MODULE_ID] = IndygoModuleData(
                id=TEST_MODULE_ID,
                type="lr-pc",
                name="Pump",
                programs=[FILT_PROGRAM],
                raw_data={"serialNumber": TEST_SERIAL},
            )

            await client.async_set_program_mode(
                TEST_MODULE_ID, FILT_PROGRAM, expected_mode
            )

            # Verify program update was sent
            _verify_request_payload(
                m,
                "PUT",
                f"{BASE_URL}/api/updatePrograms",
                {
                    "module": TEST_MODULE_ID,
                    "programs.0.programCharacteristics.mode": expected_mode,
                },
            )

            # Verify report was called
            report_key = (
                "POST",
                URL(f"{BASE_URL}/api/reportModuleDatasSent"),
            )
            assert report_key in m.requests


@pytest.mark.asyncio
@pytest.mark.parametrize("new_mode", [0, 1, 2])
async def test_set_filtration_mode_parameterized(new_mode):
    """Test setting all filtration modes."""
    if aioresponses is None:
        pytest.skip("aioresponses not installed")

    mode_auto = 2
    mode_off = 0
    filt_program = {
        "id": "prog_1",
        "programCharacteristics": {
            "mode": mode_auto if new_mode != mode_auto else mode_off,
            "programType": 4,
        },
    }

    with aioresponses() as m:
        _mock_filtration_endpoints(m)

        async with aiohttp.ClientSession() as session:
            client = _make_client(session)
            client._pool_address = TEST_POOL_ADDRESS
            client._data = IndygoPoolData(pool_id=TEST_POOL_ID)
            client._data.modules[TEST_MODULE_ID] = IndygoModuleData(
                id=TEST_MODULE_ID,
                type="lr-pc",
                name="Pump",
                programs=[filt_program],
                raw_data={"serialNumber": TEST_SERIAL},
            )

            await client.async_set_program_mode(TEST_MODULE_ID, filt_program, new_mode)

            # Verify the mode in the report call
            report_key = (
                "POST",
                URL(f"{BASE_URL}/api/reportProgramsDatasSent"),
            )
            assert report_key in m.requests


@pytest.mark.asyncio
async def test_set_filtration_mode_sync_failure():
    """Test that main update succeeds even if device push fails."""
    if aioresponses is None:
        pytest.skip("aioresponses not installed")

    with aioresponses() as m:
        # updatePrograms succeeds
        m.put(f"{BASE_URL}/api/updatePrograms", payload={"status": "ok"})
        # Device push fails
        m.post(
            f"{BASE_URL}/api/module/{TEST_POOL_ADDRESS}/programs/ABC",
            status=500,
        )

        async with aiohttp.ClientSession() as session:
            client = _make_client(session)
            client._pool_address = TEST_POOL_ADDRESS
            client._device_short_id = "ABC"
            client._data = IndygoPoolData(pool_id=TEST_POOL_ID)
            client._data.modules[TEST_MODULE_ID] = IndygoModuleData(
                id=TEST_MODULE_ID,
                type="lr-pc",
                name="Pump",
                programs=[FILT_PROGRAM],
                raw_data={"serialNumber": TEST_SERIAL},
            )

            # Should raise because report failure propagates
            with pytest.raises(IndygoPoolApiClientError):
                await client.async_set_program_mode(TEST_MODULE_ID, FILT_PROGRAM, 0)


# ---------------------------------------------------------------------------
# Remote control tests
# ---------------------------------------------------------------------------


MANUAL_URL = f"{BASE_URL}/api/module/{TEST_POOL_ADDRESS}/manual/ABC"


async def _send_boost_command(method: str, *args: int) -> dict:
    """Run a boost command and return the manual command payload sent."""
    with aioresponses() as m:
        m.post(MANUAL_URL, payload={"pool": []})

        async with aiohttp.ClientSession() as session:
            client = _make_client(session)
            client._pool_address = TEST_POOL_ADDRESS
            client._device_short_id = "ABC"
            await getattr(client, method)(*args)

        return m.requests[("POST", URL(MANUAL_URL))][0].kwargs["json"]


@pytest.mark.asyncio
async def test_start_boost():
    """Same command as the MyIndygo app."""
    if aioresponses is None:
        pytest.skip("aioresponses not installed")

    payload = await _send_boost_command("async_start_boost", 0, 2)

    assert payload == {"pool": {"index": 0, "time": "02:00", "action": 3}}


@pytest.mark.asyncio
async def test_start_boost_at_speed():
    """Variable-speed pumps get the boost speed, like the app."""
    if aioresponses is None:
        pytest.skip("aioresponses not installed")

    payload = await _send_boost_command("async_start_boost", 0, 2, 3)

    assert payload == {"pool": {"index": 0, "time": "02:00", "action": 3, "speed": 3}}


@pytest.mark.asyncio
async def test_start_boost_beyond_a_day():
    """Durations over 24 h keep the HH:MM shape, like the app."""
    if aioresponses is None:
        pytest.skip("aioresponses not installed")

    payload = await _send_boost_command("async_start_boost", 0, 72)

    assert payload["pool"]["time"] == "72:00"


@pytest.mark.asyncio
async def test_stop_boost():
    """Same stop command as the MyIndygo Android app."""
    if aioresponses is None:
        pytest.skip("aioresponses not installed")

    payload = await _send_boost_command("async_stop_boost", 1)

    assert payload == {"pool": {"index": 1, "action": 1}}


@pytest.mark.asyncio
async def test_boost_without_hardware_ids_raises():
    """Without the gateway and device ids the command cannot be routed."""
    async with aiohttp.ClientSession() as session:
        client = _make_client(session)

        with pytest.raises(IndygoPoolApiClientError):
            await client.async_stop_boost(0)


# ---------------------------------------------------------------------------
# LoRaWAN tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_synchronize_lorawan():
    """Test LoRaWAN synchronization."""
    if aioresponses is None:
        pytest.skip("aioresponses not installed")

    with aioresponses() as m:
        m.post(
            f"{BASE_URL}/modules/sendDataViaLoRaWAN",
            payload={"status": "ok"},
        )

        async with aiohttp.ClientSession() as session:
            client = _make_client(session)
            await client.async_synchronize_lorawan("mod1", True, True)

            req = m.requests[("POST", URL(f"{BASE_URL}/modules/sendDataViaLoRaWAN"))][0]
            payload = req.kwargs.get("json", {})
            assert payload["moduleId"] == "mod1"
            assert payload["sendProgram"] is True


# ---------------------------------------------------------------------------
# Token refresh tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_auto_refresh_on_401():
    """Test that a 401 triggers token refresh and retry."""
    if aioresponses is None:
        pytest.skip("aioresponses not installed")

    with aioresponses() as m:
        # _ensure_token triggers login (token_expiry=0)
        m.post(f"{BASE_URL}/oauth2/token", payload=TOKEN_RESPONSE)
        # First call returns 401
        m.post(f"{BASE_URL}/api/getUserWithHisModules", status=401)
        # Re-auth on 401
        m.post(f"{BASE_URL}/oauth2/token", payload=TOKEN_RESPONSE)
        # Retry succeeds
        m.post(f"{BASE_URL}/api/getUserWithHisModules", payload=MODULES_RESPONSE)
        # Programs for modules
        m.post(f"{BASE_URL}/api/getModuleWithHisPrograms", payload={"programs": []})
        m.post(f"{BASE_URL}/api/getModuleWithHisPrograms", payload={"programs": []})
        # Status
        m.post(f"{BASE_URL}/api/getPoolStatus", payload={})

        async with aiohttp.ClientSession() as session:
            client = _make_client(session)
            # Force token to look expired so _ensure_token re-authenticates
            client._token_expiry = 0

            data = await client.async_get_data()
            assert data is not None


# ---------------------------------------------------------------------------
# Edge case / coverage tests
# ---------------------------------------------------------------------------

FILT_PROGRAM_WITH_ID = {
    "id": "prog_1",
    "programCharacteristics": {"mode": 0, "programType": 4},
}
OTHER_PROGRAM = {
    "id": "prog_2",
    "programCharacteristics": {"mode": 1, "programType": 1},
}

PROGRAM_MODE_AUTO = 2
EXPECTED_PROGRAM_COUNT = 2


@pytest.mark.asyncio
async def test_set_filtration_mode_preserves_other_program_modes():
    """Non-target programs keep their own mode.

    The vendor apps send the whole program list back with every program
    carrying its real mode; clearing the siblings would push a null mode
    onto the spotlight and auxiliary circuits of the board.
    """
    if aioresponses is None:
        pytest.skip("aioresponses not installed")

    with aioresponses() as m:
        _mock_filtration_endpoints(m)

        async with aiohttp.ClientSession() as session:
            client = _make_client(session)
            client._pool_address = TEST_POOL_ADDRESS
            client._device_short_id = "ABC"
            client._data = IndygoPoolData(pool_id=TEST_POOL_ID)
            client._data.modules[TEST_MODULE_ID] = IndygoModuleData(
                id=TEST_MODULE_ID,
                type="lr-pc",
                name="Pump",
                programs=[FILT_PROGRAM_WITH_ID, OTHER_PROGRAM],
                raw_data={"serialNumber": TEST_SERIAL},
            )

            await client.async_set_program_mode(TEST_MODULE_ID, FILT_PROGRAM_WITH_ID, 2)

            req = m.requests[("PUT", URL(f"{BASE_URL}/api/updatePrograms"))][0]
            payload = req.kwargs.get("json", {})

            target = payload["programs"][0]
            assert target["programCharacteristics"]["mode"] == PROGRAM_MODE_AUTO

            other = payload["programs"][1]
            assert other["programCharacteristics"]["mode"] == 1
            assert other["dataChanged"] is True

            # The caller's dict must not be mutated in place.
            assert OTHER_PROGRAM["programCharacteristics"]["mode"] == 1


@pytest.mark.asyncio
async def test_set_program_mode_targets_only_requested_program():
    """Setting an auxiliary program leaves filtration untouched."""
    if aioresponses is None:
        pytest.skip("aioresponses not installed")

    with aioresponses() as m:
        _mock_filtration_endpoints(m)

        async with aiohttp.ClientSession() as session:
            client = _make_client(session)
            client._pool_address = TEST_POOL_ADDRESS
            client._device_short_id = "ABC"
            client._data = IndygoPoolData(pool_id=TEST_POOL_ID)
            client._data.modules[TEST_MODULE_ID] = IndygoModuleData(
                id=TEST_MODULE_ID,
                type="lr-pc",
                name="Pump",
                programs=[FILT_PROGRAM_WITH_ID, OTHER_PROGRAM],
                raw_data={"serialNumber": TEST_SERIAL},
            )

            await client.async_set_program_mode(TEST_MODULE_ID, OTHER_PROGRAM, 0)

            req = m.requests[("PUT", URL(f"{BASE_URL}/api/updatePrograms"))][0]
            payload = req.kwargs.get("json", {})

            assert payload["programs"][0]["programCharacteristics"]["mode"] == 0
            assert payload["programs"][1]["programCharacteristics"]["mode"] == 0
            assert payload["programs"][0]["id"] == "prog_1"
            assert payload["programs"][1]["id"] == "prog_2"


@pytest.mark.asyncio
async def test_set_program_mode_matches_on_index_without_id():
    """Programs without an id are matched on their index."""
    if aioresponses is None:
        pytest.skip("aioresponses not installed")

    filtration = {"index": 0, "programCharacteristics": {"mode": 2, "programType": 4}}
    spotlight = {"index": 1, "programCharacteristics": {"mode": 0, "programType": 2}}

    with aioresponses() as m:
        _mock_filtration_endpoints(m)

        async with aiohttp.ClientSession() as session:
            client = _make_client(session)
            client._pool_address = TEST_POOL_ADDRESS
            client._device_short_id = "ABC"
            client._data = IndygoPoolData(pool_id=TEST_POOL_ID)
            client._data.modules[TEST_MODULE_ID] = IndygoModuleData(
                id=TEST_MODULE_ID,
                type="lr-pc",
                name="Pump",
                programs=[filtration, spotlight],
                raw_data={"serialNumber": TEST_SERIAL},
            )

            await client.async_set_program_mode(TEST_MODULE_ID, spotlight, 1)

            req = m.requests[("PUT", URL(f"{BASE_URL}/api/updatePrograms"))][0]
            payload = req.kwargs.get("json", {})

            assert len(payload["programs"]) == EXPECTED_PROGRAM_COUNT
            assert (
                payload["programs"][0]["programCharacteristics"]["mode"]
                == PROGRAM_MODE_AUTO
            )
            assert payload["programs"][1]["programCharacteristics"]["mode"] == 1


@pytest.mark.asyncio
async def test_set_filtration_mode_program_not_in_list():
    """Test mode set when program ID is not found in module programs."""
    if aioresponses is None:
        pytest.skip("aioresponses not installed")

    with aioresponses() as m:
        _mock_filtration_endpoints(m)

        async with aiohttp.ClientSession() as session:
            client = _make_client(session)
            client._pool_address = TEST_POOL_ADDRESS
            client._device_short_id = "ABC"
            client._data = IndygoPoolData(pool_id=TEST_POOL_ID)
            client._data.modules[TEST_MODULE_ID] = IndygoModuleData(
                id=TEST_MODULE_ID,
                type="lr-pc",
                name="Pump",
                programs=[],  # Empty — program won't be found
                raw_data={"serialNumber": TEST_SERIAL},
            )

            await client.async_set_program_mode(TEST_MODULE_ID, FILT_PROGRAM_WITH_ID, 1)

            # Program should still be appended
            req = m.requests[("PUT", URL(f"{BASE_URL}/api/updatePrograms"))][0]
            payload = req.kwargs.get("json", {})
            assert len(payload["programs"]) == 1
            assert payload["programs"][0]["programCharacteristics"]["mode"] == 1


@pytest.mark.asyncio
async def test_get_data_with_ipx_module():
    """Test that IPX module data is merged into status."""
    if aioresponses is None:
        pytest.skip("aioresponses not installed")

    modules_with_ipx = {
        "modules": [
            MODULES_RESPONSE["modules"][0],
            MODULES_RESPONSE["modules"][1],
            {"id": "ipx_1", "type": "ipx", "name": "IPX"},
        ],
    }

    with aioresponses() as m:
        m.post(f"{BASE_URL}/api/getUserWithHisModules", payload=modules_with_ipx)
        m.post(f"{BASE_URL}/api/getModuleWithHisPrograms", payload={"programs": []})
        m.post(f"{BASE_URL}/api/getModuleWithHisPrograms", payload={"programs": []})
        m.post(f"{BASE_URL}/api/getModuleWithHisPrograms", payload={"programs": []})
        m.post(f"{BASE_URL}/api/getPoolStatus", payload={})

        async with aiohttp.ClientSession() as session:
            client = _make_client(session)
            data = await client.async_get_data()
            assert "ipx_1" in data.modules


@pytest.mark.asyncio
async def test_get_data_missing_hardware_ids_falls_back_to_sensor_only():
    """No lr-pc/ipx module (e.g. LR-MB gateway + Pool Guard² only) degrades
    to sensor-only mode instead of failing setup — see issue #216."""
    if aioresponses is None:
        pytest.skip("aioresponses not installed")

    modules = [
        {"id": "gw_1", "type": "lr-mb-10", "name": "LRMB10-01", "typeIsRelay": True},
        {
            "id": "pg_1",
            "type": "lr-pg2",
            "name": "LRPG2-0D0C15",
            "typeIsSensor": True,
            "typeIsPoolProduct": True,
        },
    ]

    with aioresponses() as m:
        m.post(
            f"{BASE_URL}/api/getUserWithHisModules",
            payload={"modules": modules},
        )
        m.post(f"{BASE_URL}/api/getModuleWithHisPrograms", payload={"programs": []})
        m.post(f"{BASE_URL}/api/getModuleWithHisPrograms", payload={"programs": []})
        m.post(
            f"{BASE_URL}/api/getPoolStatus",
            payload={
                "temperature": {"value": TEST_SENSOR_ONLY_TEMP},
                "lastPhMeasure": {"value": 8.33},
                "lastRedoxMeasure": {"value": 799},
            },
        )

        async with aiohttp.ClientSession() as session:
            client = _make_client(session)
            data = await client.async_get_data()

            assert client._pool_address is None
            assert client._device_short_id is None
            assert client._relay_id is None
            assert data.sensors["temperature"].value == TEST_SENSOR_ONLY_TEMP


POOL_LR_PC, POOL_GATEWAY = MODULES_RESPONSE["modules"]
POOL_IPX = {"id": "ipx_1", "type": "ipx", "name": "IPX", "ipxRelay": "ABC"}
OTHER_GATEWAY = {"id": "gw_2", "type": "lr-mb-10", "serialNumber": "other_pool"}
OTHER_LR_PC = {"id": "mod_2", "type": "lr-pc-vs2", "name": "Pump-XYZ"}


def _mock_module_lists(
    m, user: list, pool: list, inputs_response: dict | None = None
) -> None:
    """Mock an account whose user and pool do not list the same modules."""
    outputs = {
        TEST_MODULE_ID: [{"index": 1, "name": "Spotlight"}],
        "ipx_1": [{"ipxData": {}}, {"ipxData": {"electrolyzerMode": 2}}],
    }

    def pool_status(url, **kwargs):
        populated = "modules" in kwargs["json"].get("attributesToPopulate", [])
        payload = {"temperature": {"value": TEST_SENSOR_ONLY_TEMP}}
        return CallbackResult(
            payload=payload | ({"modules": pool} if populated else {})
        )

    def module_details(url, **kwargs):
        module_id = kwargs["json"]["module"]
        return CallbackResult(
            payload={"programs": [], "outputs": outputs.get(module_id, [])}
        )

    m.post(f"{BASE_URL}/oauth2/token", payload=TOKEN_RESPONSE, repeat=True)
    m.post(f"{BASE_URL}/api/getUserWithHisModules", payload={"modules": user})
    m.post(f"{BASE_URL}/api/getPoolStatus", callback=pool_status)
    m.post(
        f"{BASE_URL}/api/getModuleWithHisPrograms",
        callback=module_details,
        repeat=True,
    )
    m.post(
        f"{BASE_URL}/api/getModuleInputs",
        repeat=True,
        **(inputs_response or {"payload": []}),
    )


@pytest.mark.asyncio
async def test_get_data_completes_modules_listed_by_the_pool_only():
    """Modules missing from the user's list are read from the pool (#382)."""
    if aioresponses is None:
        pytest.skip("aioresponses not installed")

    ph_input = {"type": INPUT_SENSOR_TYPE_PH, "lastValue": {"value": 7.2}}
    with aioresponses() as m:
        _mock_module_lists(
            m,
            user=[POOL_GATEWAY],
            pool=[POOL_GATEWAY, POOL_LR_PC, POOL_IPX],
            inputs_response={"payload": [ph_input]},
        )

        async with aiohttp.ClientSession() as session:
            client = _make_client(session)
            data = await client.async_get_data()

        inputs_calls = m.requests[("POST", URL(f"{BASE_URL}/api/getModuleInputs"))]

    assert list(data.modules) == ["gw_1", TEST_MODULE_ID, "ipx_1"]
    assert client._pool_address == TEST_POOL_ADDRESS
    assert client._device_short_id == "ABC"
    assert data.modules[TEST_MODULE_ID].raw_data["outputs"][0]["name"] == "Spotlight"
    assert data.modules["ipx_1"].electrolyser_output is not None
    assert data.modules["ipx_1"].sensors["ph"].value == ph_input["lastValue"]["value"]
    assert [call.kwargs["json"] for call in inputs_calls] == [
        {"id": TEST_MODULE_ID},
        {"id": "ipx_1"},
    ]


@pytest.mark.parametrize(
    ("user", "pool", "expected_modules"),
    [
        pytest.param(
            [OTHER_GATEWAY, OTHER_LR_PC, POOL_GATEWAY],
            [POOL_GATEWAY, POOL_LR_PC],
            {"gw_1", TEST_MODULE_ID},
            id="other-pool-listed-first",
        ),
        pytest.param(
            [OTHER_GATEWAY, OTHER_LR_PC, POOL_GATEWAY, POOL_LR_PC],
            [POOL_GATEWAY, POOL_LR_PC],
            {"gw_1", TEST_MODULE_ID},
            id="both-pools-fully-listed",
        ),
        pytest.param(
            [POOL_GATEWAY, POOL_LR_PC],
            [POOL_LR_PC],
            {"gw_1", TEST_MODULE_ID},
            id="gateway-missing-from-pool",
        ),
        pytest.param(
            [POOL_GATEWAY, POOL_LR_PC],
            ["gw_1", TEST_MODULE_ID],
            {"gw_1", TEST_MODULE_ID},
            id="pool-modules-not-populated",
        ),
    ],
)
@pytest.mark.asyncio
async def test_get_data_addresses_the_modules_of_its_own_pool(
    user, pool, expected_modules
):
    """Commands never reach the module of another pool of the same account."""
    if aioresponses is None:
        pytest.skip("aioresponses not installed")

    with aioresponses() as m:
        _mock_module_lists(m, user=user, pool=pool)

        async with aiohttp.ClientSession() as session:
            client = _make_client(session)
            data = await client.async_get_data()

    assert set(data.modules) == expected_modules
    assert client._pool_address == TEST_POOL_ADDRESS
    assert client._device_short_id == "ABC"


@pytest.mark.asyncio
async def test_get_data_leaves_out_a_module_the_account_may_not_read():
    """A refused module neither breaks the root sensors nor asks to sign in."""
    if aioresponses is None:
        pytest.skip("aioresponses not installed")

    with aioresponses() as m:
        _mock_module_lists(
            m,
            user=[POOL_GATEWAY],
            pool=[POOL_GATEWAY, POOL_LR_PC],
            inputs_response={"status": 403},
        )

        async with aiohttp.ClientSession() as session:
            data = await _make_client(session).async_get_data()

    assert list(data.modules) == ["gw_1"]
    assert data.sensors["temperature"].value == TEST_SENSOR_ONLY_TEMP


@pytest.mark.asyncio
async def test_get_data_fails_when_a_pool_module_is_temporarily_unavailable():
    """The refresh is retried rather than set up without its controls."""
    if aioresponses is None:
        pytest.skip("aioresponses not installed")

    with aioresponses() as m:
        _mock_module_lists(
            m,
            user=[POOL_GATEWAY],
            pool=[POOL_GATEWAY, POOL_LR_PC],
            inputs_response={"status": 500},
        )

        async with aiohttp.ClientSession() as session:
            with pytest.raises(IndygoPoolApiClientCommunicationError):
                await _make_client(session).async_get_data()


@pytest.mark.asyncio
async def test_lorawan_sync_failure_logged():
    """Test LoRaWAN sync failure is caught and logged."""
    if aioresponses is None:
        pytest.skip("aioresponses not installed")

    with aioresponses() as m:
        m.post(f"{BASE_URL}/modules/sendDataViaLoRaWAN", status=500)

        async with aiohttp.ClientSession() as session:
            client = _make_client(session)
            # Should not raise
            await client.async_synchronize_lorawan("mod1")


@pytest.mark.asyncio
async def test_login_network_error():
    """Test login raises on network error."""
    async with aiohttp.ClientSession() as session:
        client = IndygoPoolApiClient("test@example.com", "pass", TEST_POOL_ID, session)
        with patch.object(
            session,
            "post",
            side_effect=aiohttp.ClientError("Network down"),
        ):
            with pytest.raises(IndygoPoolApiClientCommunicationError):
                await client.async_login()


@pytest.mark.asyncio
async def test_request_network_error():
    """Test _request raises on network error."""
    async with aiohttp.ClientSession() as session:
        client = _make_client(session)
        with patch.object(
            session,
            "request",
            side_effect=aiohttp.ClientError("Connection refused"),
        ):
            with pytest.raises(IndygoPoolApiClientCommunicationError):
                await client._request("GET", f"{BASE_URL}/test")


@pytest.mark.asyncio
async def test_set_filtration_mode_invalid_program():
    """Test error when program data has no programCharacteristics."""
    async with aiohttp.ClientSession() as session:
        client = _make_client(session)
        client._data = IndygoPoolData(pool_id=TEST_POOL_ID)

        bad_program = {"id": "prog_bad"}
        with pytest.raises(IndygoPoolApiClientError, match="programCharacteristics"):
            await client.async_set_program_mode(TEST_MODULE_ID, bad_program, 1)


# ---------------------------------------------------------------------------
# Device status fallback tests
# ---------------------------------------------------------------------------

# device_short_id = last segment of lr-pc name ("Pump-ABC" → "ABC")
_LR_PC_DEVICE_SHORT_ID = MODULES_RESPONSE["modules"][0]["name"].split("-")[-1]
DEVICE_STATUS_URL = (
    f"{BASE_URL}/v1/module/{TEST_POOL_ADDRESS}/status/{_LR_PC_DEVICE_SHORT_ID}"
)


@pytest.mark.asyncio
async def test_get_data_device_status_merged():
    """pool/sensorState from /v1/module are merged into parsed data when available."""
    if aioresponses is None:
        pytest.skip("aioresponses not installed")

    with aioresponses() as m:
        m.post(f"{BASE_URL}/api/getUserWithHisModules", payload=MODULES_RESPONSE)
        m.post(
            f"{BASE_URL}/api/getModuleWithHisPrograms",
            payload={
                "programs": [{"programCharacteristics": {"programType": 4, "mode": 2}}]
            },
        )
        m.post(f"{BASE_URL}/api/getModuleWithHisPrograms", payload={"programs": []})
        m.post(
            f"{BASE_URL}/api/getPoolStatus",
            payload={"temperature": {"date": "2023-01-01T12:00:00Z", "value": 25.5}},
        )
        m.get(
            DEVICE_STATUS_URL,
            payload={
                "pool": [
                    {"index": 0, "value": 1, "info": "Filtration", "time": "02:30"}
                ],
                "sensorState": [{"index": 0, "value": 2500}],
            },
        )

        async with aiohttp.ClientSession() as session:
            client = _make_client(session)
            data = await client.async_get_data()

        filt_mod = data.modules[TEST_MODULE_ID]
        assert "0" in filt_mod.pool_status, (
            "pool_status missing — /v1/module data not merged"
        )
        # sensorState [{"index": 0, "value": 2500}] → 25.0°C
        expected_temp_merged = 2500 / 100.0
        assert filt_mod.pool_status["0"].value == 1
        assert filt_mod.sensors["temperature"].value == expected_temp_merged
        assert "filtration_remaining_time" in filt_mod.sensors


@pytest.mark.asyncio
async def test_get_data_device_status_408_no_crash():
    """408 from /v1/module is silently skipped — no pool_status, no exception."""
    if aioresponses is None:
        pytest.skip("aioresponses not installed")

    with aioresponses() as m:
        m.post(f"{BASE_URL}/api/getUserWithHisModules", payload=MODULES_RESPONSE)
        m.post(
            f"{BASE_URL}/api/getModuleWithHisPrograms",
            payload={
                "programs": [{"programCharacteristics": {"programType": 4, "mode": 2}}]
            },
        )
        m.post(f"{BASE_URL}/api/getModuleWithHisPrograms", payload={"programs": []})
        m.post(
            f"{BASE_URL}/api/getPoolStatus",
            payload={"temperature": {"date": "2023-01-01T12:00:00Z", "value": 24.96}},
        )
        m.get(DEVICE_STATUS_URL, status=408)

        async with aiohttp.ClientSession() as session:
            client = _make_client(session)
            data = await client.async_get_data()

        filt_mod = data.modules[TEST_MODULE_ID]
        assert filt_mod.pool_status == {}, (
            "pool_status should be empty when /v1/module returns 408"
        )
        # temperature from getPoolStatus dict format
        expected_temp_fallback = 24.96
        assert filt_mod.sensors["temperature"].value == expected_temp_fallback


VS_PROGRAM = {
    "id": "prog_vs",
    "programCharacteristics": {
        "mode": 2,
        "programType": 4,
        "rule": 1,
        "defaultProgramSpeed": 2,
        "onSpeed": 2,
        "frostFreeSpeed": 1,
    },
    "windows": [{"start": 900, "end": 1080, "runningDays": 8}],
}


@pytest.mark.asyncio
async def test_update_program_characteristics_patches_only_given_fields():
    """Speed and management type changes keep the rest of the program as is."""
    if aioresponses is None:
        pytest.skip("aioresponses not installed")

    with aioresponses() as m:
        _mock_filtration_endpoints(m)

        async with aiohttp.ClientSession() as session:
            client = _make_client(session)
            client._pool_address = TEST_POOL_ADDRESS
            client._device_short_id = "ABC"
            client._data = IndygoPoolData(pool_id=TEST_POOL_ID)
            client._data.modules[TEST_MODULE_ID] = IndygoModuleData(
                id=TEST_MODULE_ID,
                type="lr-pc-vs2",
                name="Pump",
                programs=[VS_PROGRAM],
                raw_data={"serialNumber": TEST_SERIAL},
            )

            await client.async_update_program_characteristics(
                TEST_MODULE_ID, VS_PROGRAM, defaultProgramSpeed=3, onSpeed=3, rule=0
            )

            req = m.requests[("PUT", URL(f"{BASE_URL}/api/updatePrograms"))][0]
            sent = req.kwargs.get("json", {})["programs"][0]

            assert sent["programCharacteristics"] == {
                "mode": 2,
                "programType": 4,
                "rule": 0,
                "defaultProgramSpeed": 3,
                "onSpeed": 3,
                "frostFreeSpeed": 1,
            }
            assert sent["windows"] == [{"start": 900, "end": 1080, "runningDays": 8}]
            assert sent["dataChanged"] is True
            assert VS_PROGRAM["programCharacteristics"]["rule"] == 1


def _program_client(filtration: dict | None = None) -> IndygoPoolApiClient:
    """Client holding three programs, the way a Pool Command module reports them."""
    client = _make_client(aiohttp.ClientSession())
    client._pool_address = TEST_POOL_ADDRESS
    client._device_short_id = "ABC"
    client._data = IndygoPoolData(pool_id=TEST_POOL_ID)
    client._data.modules[TEST_MODULE_ID] = IndygoModuleData(
        id=TEST_MODULE_ID,
        type="lr-pc",
        name="Pump",
        programs=[
            filtration or FILT_PROGRAM,
            {"id": "prog_2", "programCharacteristics": {"mode": 0}},
            {"programCharacteristics": {"mode": 0}},
        ],
        raw_data={"serialNumber": TEST_SERIAL},
    )
    return client


@pytest.mark.asyncio
async def test_report_programs_sent_carries_program_ids_only():
    """Like the vendor app, the "sent" report lists program ids, not bodies."""
    with aioresponses() as m:
        _mock_filtration_endpoints(m)
        client = _program_client()
        try:
            await client.async_set_program_mode(TEST_MODULE_ID, FILT_PROGRAM, 2)
        finally:
            await client._session.close()

        report = m.requests[("POST", URL(f"{BASE_URL}/api/reportProgramsDatasSent"))]
        assert report[0].kwargs["json"] == {
            "module": TEST_MODULE_ID,
            "programs": ["prog_1", "prog_2"],
        }


@pytest.mark.asyncio
async def test_device_push_error_body_skips_sent_reports():
    """An ``error`` in the push answer means the module did not get the programs."""
    with aioresponses() as m:
        m.put(f"{BASE_URL}/api/updatePrograms", payload={"status": "ok"})
        m.post(
            f"{BASE_URL}/api/module/{TEST_POOL_ADDRESS}/programs/ABC",
            payload={"error": "module unreachable"},
        )
        client = _program_client()
        try:
            with pytest.raises(IndygoPoolApiClientError):
                await client.async_set_program_mode(TEST_MODULE_ID, FILT_PROGRAM, 2)
        finally:
            await client._session.close()

        assert ("POST", URL(f"{BASE_URL}/api/reportModuleDatasSent")) not in m.requests
        assert (
            "POST",
            URL(f"{BASE_URL}/api/reportProgramsDatasSent"),
        ) not in m.requests


@pytest.mark.asyncio
async def test_device_push_carries_module_speed_keys_on_pump_program():
    """The module reads its speeds from ``spPg``, ``spON``, ``spFF`` and ``spSeq``."""
    program = {
        **VS_PROGRAM,
        "programCharacteristics": {
            **VS_PROGRAM["programCharacteristics"],
            "speedSequence": 38192,
        },
    }
    with aioresponses() as m:
        _mock_filtration_endpoints(m)
        client = _program_client(program)
        try:
            await client.async_update_program_characteristics(
                TEST_MODULE_ID, program, defaultProgramSpeed=3
            )
        finally:
            await client._session.close()

        push = m.requests[
            ("POST", URL(f"{BASE_URL}/api/module/{TEST_POOL_ADDRESS}/programs/ABC"))
        ][0].kwargs["json"]["programs"]
        module_keys = {"spPg", "spON", "spFF", "spSeq"}
        pump = push[0]["programCharacteristics"]
        assert (pump["spPg"], pump["spON"], pump["spFF"], pump["spSeq"]) == (
            3,
            2,
            1,
            38192,
        )
        assert pump["defaultProgramSpeed"] == pump["spPg"]
        assert not module_keys & push[1]["programCharacteristics"].keys()

        stored = m.requests[("PUT", URL(f"{BASE_URL}/api/updatePrograms"))][0].kwargs[
            "json"
        ]["programs"][0]["programCharacteristics"]
        assert not module_keys & stored.keys()


IPX_OUTPUT_URL = "https://myindygo.com/api/outputs/out2/ipxData"


@pytest.mark.asyncio
async def test_set_ipx_data():
    """Electrolyser settings go to the IPX output, wrapped like the app does."""
    if aioresponses is None:
        pytest.skip("aioresponses not installed")

    with aioresponses() as m:
        m.post(IPX_OUTPUT_URL, payload={})
        async with aiohttp.ClientSession() as session:
            await _make_client(session).async_set_ipx_data(
                "out2", {"percentageSetpoint": 40}
            )

        payload = m.requests[("POST", URL(IPX_OUTPUT_URL))][0].kwargs["json"]

    assert payload == {"ipxData": {"percentageSetpoint": 40}}


@pytest.mark.asyncio
async def test_set_ipx_data_rejected():
    """An error in the answer is raised, not taken as applied."""
    if aioresponses is None:
        pytest.skip("aioresponses not installed")

    with aioresponses() as m:
        m.post(IPX_OUTPUT_URL, payload={"error": "bad value"})
        async with aiohttp.ClientSession() as session:
            with pytest.raises(IndygoPoolApiClientError, match="bad value"):
                await _make_client(session).async_set_ipx_data(
                    "out2", {"percentageSetpoint": 140}
                )
