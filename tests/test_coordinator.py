"""Coordinator regression tests with real PyModbus and a localhost Modbus TCP peer."""
from __future__ import annotations

import asyncio
from datetime import timedelta
import errno
import importlib
from pathlib import Path
import socketserver
import struct
import sys
import threading
import types
from typing import Any
import unittest
from unittest.mock import Mock, patch

from pymodbus.exceptions import ModbusException, ModbusIOException


class UpdateFailed(Exception):
    """Minimal Home Assistant UpdateFailed stub."""


class HassStub:
    """Dispatch synchronous I/O onto a real worker thread."""

    async def async_add_executor_job(self, operation, *args):
        return await asyncio.to_thread(operation, *args)


class CoordinatorStub:
    """Minimal DataUpdateCoordinator stub for isolated unit tests."""

    def __class_getitem__(cls, item: Any) -> type:
        return cls

    def __init__(self, hass: HassStub, logger: Any, **kwargs: Any) -> None:
        self.hass = hass
        self.base_shutdown_called = False

    async def async_shutdown(self) -> None:
        self.base_shutdown_called = True


def _load_coordinator_module():
    """Import custom_components.ffes_sauna.coordinator with minimal HA stubs."""
    stubs = {
        name: types.ModuleType(name)
        for name in (
            "homeassistant",
            "homeassistant.core",
            "homeassistant.helpers",
            "homeassistant.helpers.update_coordinator",
        )
    }
    stubs["homeassistant.core"].HomeAssistant = HassStub
    stubs["homeassistant.helpers.update_coordinator"].DataUpdateCoordinator = CoordinatorStub
    stubs["homeassistant.helpers.update_coordinator"].UpdateFailed = UpdateFailed

    package_name = "_ffes_sauna_test_pkg"
    package = types.ModuleType(package_name)
    package.__path__ = [
        str(Path(__file__).resolve().parents[1] / "custom_components" / "ffes_sauna")
    ]
    sys.modules[package_name] = package
    with patch.dict(sys.modules, stubs):
        coord_mod = importlib.import_module(f"{package_name}.coordinator")
        const_mod = importlib.import_module(f"{package_name}.const")
    return coord_mod, const_mod


coordinator_module, const = _load_coordinator_module()


def _recv_exact(conn, count: int) -> bytes | None:
    buf = b""
    while len(buf) < count:
        chunk = conn.recv(count - len(buf))
        if not chunk:
            return None
        buf += chunk
    return buf


class _ModbusHandler(socketserver.BaseRequestHandler):
    """Serve synthetic FFES register and coil snapshots on localhost."""

    def handle(self) -> None:
        self.request.settimeout(5)
        try:
            while header := _recv_exact(self.request, 7):
                transaction, protocol, size, device = struct.unpack(">HHHB", header)
                body = _recv_exact(self.request, size - 1)
                if body is None:
                    return
                function, address, count = struct.unpack(">BHH", body)
                if address != 1:
                    raise AssertionError(f"Unexpected register address: {address}")

                if self.server.drop_next_request:
                    self.server.drop_next_request = False
                    return

                if function == 3:
                    values = [0] * count
                    values[const.REG_TEMPERATURE_ACTUAL] = self.server.temp1_raw
                    values[const.REG_TEMP2_ACTUAL] = self.server.temp2_raw
                    values[const.REG_TEMPERATURE_SET] = 80
                    values[const.REG_SAUNA_PROFILE] = 2
                    values[const.REG_SESSION_TIME] = 234  # 02:34 = 154 min
                    values[const.REG_VENTILATION_TIME] = 15  # 00:15 = 15 min
                    values[const.REG_MODULE_UPTIME_MINUTES] = 4758
                    values[const.REG_MODULE_FREE_HEAP_KB] = 158
                    values[const.REG_CONTROLLER_MODEL] = 2
                    payload = struct.pack(">BB", function, count * 2)
                    payload += struct.pack(">" + "H" * count, *values)
                elif function == 1:
                    nbytes = (count + 7) // 8
                    coil_bytes = bytearray(nbytes)
                    if self.server.door_open:
                        coil_bytes[const.REG_IN8_STATE // 8] |= 1 << (const.REG_IN8_STATE % 8)
                    payload = bytes([function, nbytes]) + bytes(coil_bytes)
                else:
                    self.server.write_attempts += 1
                    raise AssertionError("Test peer rejects write requests")

                self.request.sendall(
                    struct.pack(">HHHB", transaction, protocol, len(payload) + 1, device)
                    + payload
                )
        except (ConnectionError, TimeoutError):
            return


class _ModbusServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


class CoordinatorRecoveryTests(unittest.IsolatedAsyncioTestCase):
    """Verify socket recovery, single-retry reads, once-only writes, locking, and shutdown."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.server = _ModbusServer(("127.0.0.1", 0), _ModbusHandler)
        cls.server.write_attempts = 0
        cls.server.drop_next_request = False
        cls.server_thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.server_thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.server_thread.join(timeout=3)
        if cls.server.write_attempts:
            raise AssertionError("A real write request reached the test peer")

    async def asyncSetUp(self) -> None:
        self.server.drop_next_request = False
        self.server.temp1_raw = 22
        self.server.temp2_raw = 20
        self.server.door_open = False
        self.coordinator = coordinator_module.FFESSaunaCoordinator(
            HassStub(),
            "127.0.0.1",
            self.server.server_address[1],
            1,
            "test_sauna",
            timedelta(seconds=10),
        )

    async def asyncTearDown(self) -> None:
        await self.coordinator.async_shutdown()

    async def _read_snapshot(self) -> dict[str, Any]:
        data = await self.coordinator._async_update_data()
        self.assertEqual(data["temperature_actual"], 22)
        self.assertEqual(data["temperature_set"], 80)
        return data

    async def test_connection_deferred_until_executor_read(self) -> None:
        self.assertIsNone(self.coordinator._client)
        await self._read_snapshot()
        self.assertIsNotNone(self.coordinator._client)
        self.assertTrue(self.coordinator._client.connected)

    async def test_negative_signed_int16_temperatures_decoded(self) -> None:
        self.server.temp1_raw = 0xFFFF  # -1 °C
        self.server.temp2_raw = 0xFFEC  # -20 °C
        data = await self.coordinator._async_update_data()
        self.assertEqual(data["temperature_actual"], -1)
        self.assertEqual(data["temperature_2_actual"], -20)

    async def test_hhmm_times_door_and_module_telemetry_decoded(self) -> None:
        self.server.door_open = True
        data = await self.coordinator._async_update_data()
        self.assertEqual(data["session_time_raw"], 234)
        self.assertEqual(data["session_time"], 154)
        self.assertEqual(data["ventilation_time"], 15)
        self.assertTrue(data["door_open"])
        self.assertEqual(data["module_uptime_minutes"], 4758)
        self.assertEqual(data["module_free_heap_kb"], 158)
        self.assertEqual(const.minutes_to_hhmm(60), 100)
        self.assertEqual(const.minutes_to_hhmm(90), 130)
        self.assertEqual(const.minutes_to_hhmm(154), 234)
        self.assertEqual(const.minutes_to_hhmm(1200), 2000)
        self.assertEqual(const.hhmm_to_minutes(2000), 1200)

    async def test_broken_pipe_reconnects_immediately_on_read(self) -> None:
        await self._read_snapshot()
        stale_client = self.coordinator._client

        with patch.object(
            stale_client,
            "read_holding_registers",
            side_effect=BrokenPipeError(errno.EPIPE, "Broken pipe"),
        ) as read_mock:
            data = await self._read_snapshot()
            read_mock.assert_called_once()

        self.assertEqual(data["temperature_actual"], 22)
        self.assertFalse(stale_client.connected)
        self.assertIsNotNone(self.coordinator._client)
        self.assertIsNot(self.coordinator._client, stale_client)

    async def test_connection_reset_reconnects_immediately_on_read(self) -> None:
        await self._read_snapshot()
        stale_client = self.coordinator._client

        with patch.object(
            stale_client,
            "read_holding_registers",
            side_effect=ConnectionResetError(errno.ECONNRESET, "Connection reset by peer"),
        ):
            data = await self._read_snapshot()

        self.assertEqual(data["temperature_actual"], 22)
        self.assertFalse(stale_client.connected)
        self.assertIsNot(self.coordinator._client, stale_client)

    async def test_real_peer_drop_reconnects_end_to_end(self) -> None:
        await self._read_snapshot()
        stale_client = self.coordinator._client

        self.server.drop_next_request = True
        data = await self._read_snapshot()

        self.assertEqual(data["temperature_actual"], 22)
        self.assertFalse(stale_client.connected)
        self.assertIsNotNone(self.coordinator._client)
        self.assertIsNot(self.coordinator._client, stale_client)

    async def test_coil_modbus_io_exception_triggers_reconnect(self) -> None:
        await self._read_snapshot()
        stale_client = self.coordinator._client

        with patch.object(
            stale_client,
            "read_coils",
            return_value=ModbusIOException("Connection closed"),
        ):
            data = await self._read_snapshot()

        self.assertEqual(data["temperature_actual"], 22)
        self.assertFalse(stale_client.connected)
        self.assertIsNot(self.coordinator._client, stale_client)

    async def test_persistent_outage_fails_cleanly_without_parse_error_and_recovers(self) -> None:
        await self._read_snapshot()
        stale_client = self.coordinator._client

        failing_client = Mock()
        failing_client.connect.return_value = False

        with (
            patch.object(
                stale_client,
                "read_holding_registers",
                side_effect=BrokenPipeError(errno.EPIPE, "Broken pipe"),
            ),
            patch.object(coordinator_module, "ModbusTcpClient", return_value=failing_client),
        ):
            with self.assertRaises(UpdateFailed) as caught:
                await self.coordinator._async_update_data()

        self.assertIn("Error communicating", str(caught.exception))
        self.assertNotIn("parsing", str(caught.exception))
        self.assertFalse(stale_client.connected)
        self.assertIsNone(self.coordinator._client)
        failing_client.close.assert_called_once()

        # Subsequent poll when already disconnected should not double-connect on failure.
        failing_client.reset_mock()
        with patch.object(coordinator_module, "ModbusTcpClient", return_value=failing_client):
            with self.assertRaisesRegex(UpdateFailed, "Cannot connect"):
                await self.coordinator._async_update_data()
        failing_client.connect.assert_called_once()
        failing_client.close.assert_called_once()
        self.assertIsNone(self.coordinator._client)

        # Once device returns, next poll connects fresh and succeeds.
        await self._read_snapshot()

    async def _assert_write_never_replays(self, client_method: str, worker: str, value: Any) -> None:
        await self._read_snapshot()
        client = self.coordinator._client

        with patch.object(
            client,
            client_method,
            side_effect=BrokenPipeError(errno.EPIPE, "write outcome unknown"),
        ) as write_mock:
            with self.assertRaisesRegex(OSError, "write outcome unknown"):
                await self.coordinator.hass.async_add_executor_job(
                    getattr(self.coordinator, worker), 0, value
                )
            write_mock.assert_called_once()

        self.assertFalse(client.connected)
        self.assertIsNone(self.coordinator._client)
        await self._read_snapshot()

    async def test_failed_register_write_is_not_replayed(self) -> None:
        await self._assert_write_never_replays("write_register", "_write_register_sync", 75)

    async def test_failed_coil_write_is_not_replayed(self) -> None:
        await self._assert_write_never_replays("write_coil", "_write_coil_sync", True)

    async def test_io_operations_are_serialized(self) -> None:
        await self._read_snapshot()
        active = maximum = 0
        counter_lock = threading.Lock()
        entered = threading.Event()
        release = threading.Event()

        def operation(block: bool = False) -> None:
            nonlocal active, maximum
            with counter_lock:
                active += 1
                maximum = max(maximum, active)
            if block:
                entered.set()
                if not release.wait(3):
                    raise AssertionError("Test operation was not released")
            with counter_lock:
                active -= 1

        first = asyncio.create_task(
            asyncio.to_thread(self.coordinator._execute_modbus, operation, True)
        )
        self.assertTrue(await asyncio.to_thread(entered.wait, 3))
        second = asyncio.create_task(
            asyncio.to_thread(self.coordinator._execute_modbus, operation)
        )
        release.set()
        await asyncio.gather(first, second)
        self.assertEqual(maximum, 1)

    async def test_shutdown_cleans_base_and_prevents_reconnect(self) -> None:
        await self._read_snapshot()
        client = self.coordinator._client

        await self.coordinator.async_shutdown()
        self.assertTrue(self.coordinator.base_shutdown_called)
        self.assertFalse(client.connected)
        self.assertIsNone(self.coordinator._client)

        with self.assertRaisesRegex(UpdateFailed, "shutting down"):
            await self.coordinator._async_update_data()
        self.assertIsNone(self.coordinator._client)


if __name__ == "__main__":
    unittest.main()
