"""Regression tests for local bridge address recovery.

Run with Python 3.12 and aiohttp:
    python -m unittest discover -s tests -p test_bridge_address.py

The HTTP/Supervisor and HA entry boundaries are mocked; no running HA or
Playwright instance is required.
"""

from __future__ import annotations

import importlib
import os
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp


HOST = "http://ecbbef75-polyconnect-bridge:8765"
OLD = "http://172.30.33.1:8765"
CURRENT = "http://172.30.33.2:8765"
NEW = "http://172.30.33.3:8765"
SLUG = "ecbbef75_polyconnect_bridge"
LOCAL = "local_polyconnect_bridge"


class FakeResponse:
    def __init__(self, data, status=200):
        self.data = data
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        pass

    async def json(self):
        return {"data": self.data}


class FakeSession:
    def __init__(self, records):
        self.records = records

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        pass

    def get(self, url):
        if url.endswith("/addons"):
            return FakeResponse({"addons": [{"slug": slug} for slug in self.records]})
        return FakeResponse(self.records[url.split("/")[-2]])


def info(hostname="ecbbef75-polyconnect-bridge", ip="172.30.33.2", state="started"):
    return {"hostname": hostname, "ip_address": ip, "state": state}


class BridgeAddressTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        # Load the real integration modules under an isolated package name.
        # Only HA-specific imports are stubbed, avoiding a full HA install.
        cls.package_name = "_polyconnect_address_test"
        package = ModuleType(cls.package_name)
        package.__path__ = [
            str(Path(__file__).resolve().parents[1] / "custom_components/polyconnect")
        ]
        sys.modules[cls.package_name] = package
        ha = ModuleType("homeassistant")
        ha.__path__ = []
        exceptions = ModuleType("homeassistant.exceptions")
        exceptions.HomeAssistantError = type("HomeAssistantError", (Exception,), {})
        exceptions.ConfigEntryNotReady = type("ConfigEntryNotReady", (Exception,), {})
        entries = ModuleType("homeassistant.config_entries")
        entries.ConfigEntry = object
        core = ModuleType("homeassistant.core")
        core.HomeAssistant = object
        helpers = ModuleType("homeassistant.helpers")
        helpers.device_registry = SimpleNamespace(DeviceEntry=object)
        coordinator = ModuleType(cls.package_name + ".coordinator")
        coordinator.PolyconnectCoordinator = MagicMock()
        with patch.dict(sys.modules, {
            "homeassistant": ha,
            "homeassistant.exceptions": exceptions,
            "homeassistant.config_entries": entries,
            "homeassistant.core": core,
            "homeassistant.helpers": helpers,
            cls.package_name + ".coordinator": coordinator,
        }):
            cls.discovery = importlib.import_module(cls.package_name + ".bridge_discovery")
            cls.api = importlib.import_module(cls.package_name + ".api")
            # Import the actual setup code as a submodule of the test package.
            cls.setup = importlib.import_module(cls.package_name + ".__init__")

    @classmethod
    def tearDownClass(cls):
        for name in tuple(sys.modules):
            if name == cls.package_name or name.startswith(cls.package_name + "."):
                sys.modules.pop(name, None)

    async def discover(self, records, configured_url=None):
        with patch.dict(os.environ, {"SUPERVISOR_TOKEN": "mock-token"}), patch.object(
            self.discovery.aiohttp, "ClientSession", return_value=FakeSession(records)
        ):
            return await self.discovery.async_detect_addon(configured_url)

    async def test_stopped_duplicate_is_skipped_and_hostname_preferred(self):
        bridge = await self.discover({
            LOCAL: info("local-polyconnect-bridge", "0.0.0.0", "stopped"),
            SLUG: info(),
        })
        self.assertEqual(bridge.urls, (HOST, CURRENT))

    async def test_multiple_running_bridges_require_a_matching_address(self):
        records = {LOCAL: info("local-polyconnect-bridge", "172.30.33.4"), SLUG: info()}
        self.assertIsNone(await self.discover(records, OLD))
        self.assertEqual((await self.discover(records, HOST)).slug, SLUG)

    async def test_missing_known_hostname_does_not_switch_to_another_bridge(self):
        self.assertIsNone(await self.discover({
            LOCAL: info("local-polyconnect-bridge", "172.30.33.4")
        }, HOST))

    async def test_no_supervisor_token(self):
        with patch.dict(os.environ, {"SUPERVISOR_TOKEN": ""}):
            self.assertIsNone(await self.discovery.async_detect_addon())

    async def test_missing_hostname_falls_back_to_ip(self):
        bridge = await self.discover({SLUG: info("")})
        self.assertEqual(bridge.urls, (CURRENT,))

    async def test_setup_migrates_ip_without_changing_identity(self):
        entry = SimpleNamespace(
            data={"bridge_url": OLD, "other": "retained"}, options={"scan_interval": 2},
            entry_id="original-entry", unique_id=OLD,
            async_on_unload=MagicMock(), add_update_listener=MagicMock(),
        )

        def update_entry(target, **changes):
            self.assertEqual(set(changes), {"data"})
            target.data = changes["data"]

        manager = SimpleNamespace(
            async_update_entry=MagicMock(side_effect=update_entry),
            async_forward_entry_setups=AsyncMock(),
        )
        hass = SimpleNamespace(config_entries=manager)
        coordinator = SimpleNamespace(
            async_discover_pumps=AsyncMock(return_value=[{"name": "Pool"}]),
            async_config_entry_first_refresh=AsyncMock(),
        )
        bridge = self.discovery.BridgeAddon(SLUG, "ecbbef75-polyconnect-bridge", "172.30.33.2")
        with patch.object(self.setup, "async_detect_addon", AsyncMock(return_value=bridge)), patch.object(
            self.setup, "PolyconnectCoordinator", return_value=coordinator
        ):
            self.assertTrue(await self.setup.async_setup_entry(hass, entry))
        self.assertEqual(entry.data, {"bridge_url": HOST, "other": "retained"})
        self.assertEqual(entry.entry_id, "original-entry")
        self.assertEqual(entry.unique_id, OLD)
        self.assertEqual(entry.options, {"scan_interval": 2})

    async def test_stale_ip_recovers_prefer_hostname(self):
        client = self.api.PolyconnectAPI(OLD)
        bridge = self.discovery.BridgeAddon(SLUG, "ecbbef75-polyconnect-bridge", "172.30.33.2")
        request = AsyncMock(side_effect=[self.api.BridgeConnectionError("offline"), {"pumps": []}])
        with patch.object(client, "_request", request), patch.object(
            self.api, "async_detect_addon", AsyncMock(return_value=bridge)
        ):
            self.assertEqual(await client.get_pumps(), {"pumps": []})
        self.assertEqual(request.await_args.kwargs["bridge_url"], HOST)
        self.assertEqual(client._bridge_url, HOST)

    async def test_ip_changes_again_after_dns_fallback(self):
        client = self.api.PolyconnectAPI(HOST)
        bridge1 = self.discovery.BridgeAddon(SLUG, "ecbbef75-polyconnect-bridge", "172.30.33.2")
        bridge2 = self.discovery.BridgeAddon(SLUG, "ecbbef75-polyconnect-bridge", "172.30.33.3")
        error = self.api.BridgeConnectionError("offline")
        request = AsyncMock(side_effect=[error, {"ok": True}, error, error, {"ok": True}])
        detect = AsyncMock(side_effect=[bridge1, bridge2])
        with patch.object(client, "_request", request), patch.object(self.api, "async_detect_addon", detect):
            self.assertEqual(await client.get_health(), {"ok": True})
            self.assertEqual(client._bridge_url, CURRENT)
            self.assertEqual(await client.get_health(), {"ok": True})
            self.assertEqual(client._bridge_url, NEW)
        self.assertEqual([x.args[0] for x in detect.await_args_list], [HOST, HOST])

    async def test_external_manual_url_preserved(self):
        client = self.api.PolyconnectAPI("http://192.168.1.50:8765")
        detect = AsyncMock()
        with patch.object(client, "_request", AsyncMock(side_effect=self.api.BridgeConnectionError("offline"))), patch.object(
            self.api, "async_detect_addon", detect
        ):
            with self.assertRaises(self.api.BridgeConnectionError):
                await client.get_health()
        detect.assert_not_awaited()

    async def test_connector_failure_is_classified_as_recoverable(self):
        client = self.api.PolyconnectAPI(HOST)
        context = MagicMock()
        context.__aenter__ = AsyncMock(side_effect=aiohttp.ClientConnectorError(
            SimpleNamespace(host="bridge", port=8765, ssl=False), OSError("offline")
        ))
        session = SimpleNamespace(request=MagicMock(return_value=context))
        with patch.object(client, "_session_", AsyncMock(return_value=session)):
            with self.assertRaisesRegex(self.api.BridgeConnectionError, HOST):
                await client._request("GET", "/health")

    async def test_no_retry_for_auth_failure_or_write(self):
        client = self.api.PolyconnectAPI(HOST)
        detect = AsyncMock()
        with patch.object(self.api, "async_detect_addon", detect):
            with patch.object(client, "_request", AsyncMock(side_effect=self.api.AuthExpiredError("auth"))):
                with self.assertRaises(self.api.AuthExpiredError):
                    await client.get_health()
            with patch.object(client, "_request", AsyncMock(side_effect=self.api.BridgeConnectionError("offline"))) as request:
                with self.assertRaises(self.api.BridgeConnectionError):
                    await client.turn_on("pump")
                self.assertEqual(request.await_count, 1)
        detect.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
