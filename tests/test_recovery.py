"""Run with python -m unittest discover -s tests -v and the pinned pyads."""

import asyncio
import ctypes
import importlib
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import pyads
from pyads import constants
from pyads.testserver import AdsTestServer, AdvancedHandler, PLCVariable


class Entity:
    """Only HA lifecycle methods used by AdsEntity."""

    async def async_added_to_hass(self):
        pass

    async def async_will_remove_from_hass(self):
        pass

    def async_write_ha_state(self):
        self.updates.append((self.available, self._state_dict.copy()))


# Load the production files without requiring HA Core or running package setup.
package = ModuleType("test_component")
package.__path__ = [str(Path(__file__).resolve().parents[1] / "custom_components/ads_twincat")]
modules = {
    "test_component": package,
    "homeassistant.util.hass_dict": SimpleNamespace(HassKey=str),
    "homeassistant.helpers.entity": SimpleNamespace(Entity=Entity),
}
with patch.dict(sys.modules, modules):
    AdsHub = importlib.import_module("test_component.hub").AdsHub
    AdsEntity = importlib.import_module("test_component.entity").AdsEntity
    diagnostics = importlib.import_module("test_component.diagnostics")
    const = importlib.import_module("test_component.const")


class Client:
    """Deterministic failures, including reused notification handles."""

    is_open = False
    state = pyads.ADSSTATE_RUN
    error = None

    def __init__(self):
        self.values = {"light": True, "temp": 215, "pos": 0}
        self.active = {}
        self.writes = []
        self.parse_notification = pyads.Connection.parse_notification.__get__(self)

    def open(self):
        self.is_open = True

    def close(self):
        self.is_open = False
        self.active.clear()

    def set_timeout(self, ms):
        pass

    def read_state(self):
        if self.error:
            raise pyads.ADSError(self.error)
        return (self.state, 0)

    def read_by_name(self, name, datatype, handle):
        if name not in self.values:
            raise pyads.ADSError(1808)
        return self.values[name]

    def write_by_name(self, name, value, datatype):
        if self.error:
            raise pyads.ADSError(self.error)
        self.writes.append((name, value))

    def add_device_notification(self, name, attr, callback):
        if name not in self.values:
            raise pyads.ADSError(1808)
        handle = 1
        while handle in self.active:
            handle += 1
        self.active[handle] = callback
        return handle, 100 + handle

    def del_device_notification(self, handle, user):
        del self.active[handle]


def sample(callback, value):
    header = pyads.structs.SAdsNotificationHeader()
    header.cbSampleSize = 0 if value is None else 1
    header.data = value or 0
    callback(ctypes.pointer(header), "ignored")


class Recovery(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.hass = SimpleNamespace(
            loop=asyncio.get_running_loop(), async_add_executor_job=asyncio.to_thread
        )
        self.client = Client()
        self.hub = AdsHub(self.client, self.hass)
        self.hass.data = {const.DATA_ADS: self.hub}
        self.addAsyncCleanup(self.hub.async_stop)
        self.assertTrue(await self.check())

    async def check(self):
        result = await asyncio.to_thread(self.hub.check_connection)
        await asyncio.sleep(0)
        return result

    async def entity(self, name="light", dtype=pyads.PLCTYPE_BOOL, factor=None):
        entity = AdsEntity(self.hub, name, name)
        entity.hass = self.hass
        entity.updates = []
        await entity.async_added_to_hass()
        await entity.async_initialize_device(name, dtype, factor=factor)
        await asyncio.sleep(0)
        return entity

    async def test_stop_run_restores_snapshot_and_ignores_old_callback(self):
        entity = await self.entity()
        old = self.client.active[1]
        self.assertTrue(entity.available)
        self.client.state = pyads.ADSSTATE_STOP
        self.assertFalse(await self.check())
        self.assertFalse(entity.updates[-1][0])
        self.assertIsNone(self.hub.write_by_name("light", True, pyads.PLCTYPE_BOOL))
        self.client.values["light"] = False
        self.client.state = pyads.ADSSTATE_RUN
        self.assertTrue(await self.check())
        await asyncio.to_thread(sample, old, 1)
        self.assertEqual(entity.updates[-1], (True, {"state": False}))
        await asyncio.to_thread(sample, self.client.active[1], 1)
        self.assertEqual(entity.updates[-1], (True, {"state": True}))
        self.assertEqual(self.client.writes, [])

    async def test_repeated_outages_do_not_duplicate_listeners(self):
        sensor = await self.entity("temp", pyads.PLCTYPE_INT, factor=10)
        await self.entity()
        for i in range(10):
            self.client.error = 1861
            self.assertFalse(await self.check())
            self.assertFalse(sensor.available)
            self.client.error = None
            self.client.values["temp"] += 1
            self.assertTrue(await self.check())
            self.assertEqual(len(self.client.active), 2)
        self.assertEqual(sensor.updates[-1], (True, {"state": 22.5}))
        data = await diagnostics.async_get_config_entry_diagnostics(self.hass, None)
        self.assertEqual(data["recoveries"], 10)
        self.assertEqual(data["subscriptions_active"], 2)
        self.assertNotIn("temp", str(data))

    async def test_newer_push_wins_over_registration_read(self):
        def read_during_update(name, dtype, handle):
            sample(self.client.active[1], 91)
            return 17

        with patch.object(self.client, "read_by_name", read_during_update):
            entity = await self.entity("pos", pyads.PLCTYPE_BYTE)
        self.assertEqual(entity.updates[-1], (True, {"state": 91}))

    async def test_route_failure_releases_partial_port(self):
        client = pyads.Connection("127.0.0.1.1.1", const.DEFAULT_PORT, "127.0.0.1")
        hub = AdsHub(client, self.hass)
        with (
            patch("pyads.connection.adsPortOpenEx", return_value=12345),
            patch("pyads.connection.linux", True),
            patch("pyads.connection.adsAddRoute", side_effect=pyads.ADSError(7)),
            patch("pyads.pyads_ex.adsPortCloseEx") as close_port,
        ):
            self.assertFalse(await asyncio.to_thread(hub.check_connection))
            close_port.assert_called_once_with(12345)
            self.assertFalse(client.is_open)
        await hub.async_stop()

    async def test_deleted_symbol_is_isolated_and_retried(self):
        healthy = await self.entity()
        missing = await self.entity("renamed")
        self.assertTrue(healthy.available)
        self.assertFalse(missing.available)
        self.client.values["renamed"] = False
        self.assertTrue(await self.check())
        self.assertTrue(missing.available)

    async def test_null_sample_rebinds_while_still_running(self):
        entity = await self.entity()
        await asyncio.to_thread(sample, self.client.active[1], None)
        self.assertFalse(entity.available)
        self.client.values["light"] = False
        self.assertTrue(await self.check())
        self.assertEqual(entity.updates[-1], (True, {"state": False}))
        self.assertEqual(self.hub.diagnostics()["invalidations"], 1)

    async def test_silent_loss_with_no_state_transition(self):
        entity = await self.entity("pos", pyads.PLCTYPE_BYTE)
        self.client.values["pos"] = 73
        self.hub._next_verify = 0
        self.assertTrue(await self.check())
        self.assertEqual(entity.updates[-1], (True, {"state": 73}))
        self.assertEqual(len(self.client.active), 1)
        self.assertEqual(self.hub.diagnostics()["registrations_total"], 2)

    async def test_write_failure_is_not_replayed(self):
        entity = await self.entity()
        self.client.error = 1861
        await asyncio.to_thread(self.hub.write_by_name, "light", True, pyads.PLCTYPE_BOOL)
        self.assertFalse(entity.available)
        self.client.error = None
        self.assertTrue(await self.check())
        self.assertEqual(self.client.writes, [])

    async def test_failed_registration_does_not_forget_pending_entities(self):
        self.client.error = 1861
        self.assertFalse(await self.check())
        sensor = await self.entity("temp", pyads.PLCTYPE_INT, factor=10)
        self.client.error = None
        self.assertTrue(await self.check())
        self.assertEqual(sensor.updates[-1], (True, {"state": 21.5}))

    async def test_bad_symbol_length_does_not_disable_other_entities(self):
        read = self.client.read_by_name

        def read_bad(name, dtype, handle):
            if name == "pos":
                raise RuntimeError("Insufficient data (expected 2 bytes, 1 were read).")
            return read(name, dtype, handle)

        with patch.object(self.client, "read_by_name", read_bad):
            missing = await self.entity("pos", pyads.PLCTYPE_INT)
            healthy = await self.entity()
            self.assertFalse(missing.available)
            self.assertTrue(healthy.available)
            self.assertEqual(len(self.client.active), 1)
        self.assertTrue(await self.check())
        self.assertTrue(missing.available)

    async def test_remove_and_shutdown(self):
        entity = await self.entity()
        await entity.async_will_remove_from_hass()
        self.assertFalse(self.client.active)
        self.assertTrue(await self.check())
        self.assertFalse(self.client.active)
        await self.hub.async_stop()
        self.assertFalse(await self.check())
        self.assertFalse(self.client.is_open)

    async def test_single_timer_backoff_and_cancel(self):
        schedule = Mock()
        helper = SimpleNamespace(async_call_later=schedule)
        with patch.dict(sys.modules, {"homeassistant.helpers.event": helper}):
            self.hub.start()
            self.hub.start()
            schedule.assert_called_once()
            for code, delay in [(1861, 5), (1861, 1), (None, 2)]:
                self.client.error = code
                _, seconds, task = schedule.call_args.args
                self.assertEqual(seconds, delay)
                await task(None)
            self.assertEqual(schedule.call_args.args[1], 5)
            await self.hub.async_stop()
            schedule.return_value.assert_called_once_with()


class Loopback(unittest.IsolatedAsyncioTestCase):
    async def test_pyads_tcp_subscription_and_reconnect(self):
        """Real AdsLib and pyads test server. No external PLC or HA is contacted."""
        handler = AdvancedHandler()
        var = PLCVariable("MAIN.test", 0, constants.ADST_UINT8, "BYTE")
        # AdvancedHandler looks up notification registrations by index pair.
        var.index_group = constants.ADSIGRP_SYM_VALBYHND
        var.index_offset = var.handle
        handler.add_variable(var)
        hass = SimpleNamespace(loop=asyncio.get_running_loop(), async_add_executor_job=asyncio.to_thread)
        client = pyads.Connection("127.0.0.1.1.1", const.DEFAULT_PORT, "127.0.0.1")
        hub = AdsHub(client, hass)
        values = []
        with AdsTestServer(handler=handler, logging=False) as server:
            await asyncio.sleep(0.1)
            try:
                self.assertTrue(await asyncio.to_thread(hub.check_connection))
                await asyncio.to_thread(hub.add_device_notification, var.name, pyads.PLCTYPE_BYTE, values.append)
                self.assertEqual(values, [0])
                await asyncio.to_thread(var.write, bytes([200]))
                self.assertEqual(values[-1], 200)
                with patch.object(client, "read_state", return_value=(pyads.ADSSTATE_STOP, 0)):
                    self.assertFalse(await asyncio.to_thread(hub.check_connection))
                self.assertFalse(var.notifications)
                var.value = bytes([37])
                self.assertTrue(await asyncio.to_thread(hub.check_connection))
                self.assertEqual(values[-1], 37)
                await asyncio.to_thread(var.write, bytes([51]))
                self.assertEqual(values[-1], 51)
                # Drop the actual TCP connection with the PLC still in RUN.
                await asyncio.to_thread(server.clients[-1].close)
                var.unregister_notification()
                self.assertFalse(await asyncio.to_thread(hub.check_connection))
                var.value = bytes([61])
                self.assertTrue(await asyncio.to_thread(hub.check_connection))
                self.assertEqual(values[-1], 61)
                self.assertEqual(len(var.notifications), 1)
            finally:
                await hub.async_stop()
            self.assertFalse(var.notifications)
