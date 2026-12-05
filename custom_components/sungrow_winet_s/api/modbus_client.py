"""Raw Modbus TCP client for Sungrow inverters.

Based on working implementation that uses raw socket communication
instead of pymodbus library for better Sungrow compatibility.
"""
from __future__ import annotations

import asyncio
import logging
import socket
import ssl
import struct
from typing import Any

from ..const import MODBUS_REGISTERS, MODBUS_HOLDING_REGISTERS, RUNNING_STATES

_LOGGER = logging.getLogger(__name__)

# Modbus Function Codes
FC_READ_HOLDING_REGISTERS = 0x03
FC_READ_INPUT_REGISTERS = 0x04
FC_WRITE_SINGLE_REGISTER = 0x06

# Default delay between Modbus requests on WiNet-S (seconds). 20-50 ms typical.
DEFAULT_INTER_REQUEST_DELAY = 0.030


class SungrowModbusClient:
    """Client for communicating with Sungrow inverter via raw Modbus TCP."""

    def __init__(
        self,
        host: str,
        port: int = 502,
        slave_id: int = 1,
        use_tls: bool = False,
        inter_request_delay: float = DEFAULT_INTER_REQUEST_DELAY,
        timeout: float = 8.0,
    ) -> None:
        """Initialize the Modbus client."""
        self._host = host
        self._port = int(port)
        self._slave_id = int(slave_id)
        self._use_tls = use_tls
        self._socket: socket.socket | ssl.SSLSocket | None = None
        self._lock = asyncio.Lock()
        self._transaction_id = 0
        self._timeout = timeout
        self._inter_request_delay = inter_request_delay
        self._consecutive_errors = 0
        self._max_consecutive_errors = 3

    def _get_next_transaction_id(self) -> int:
        self._transaction_id = (self._transaction_id + 1) & 0xFFFF
        return self._transaction_id

    def _build_modbus_request(self, function_code: int, address: int, count: int) -> bytes:
        transaction_id = self._get_next_transaction_id()
        protocol_id = 0
        data = struct.pack(">HH", address, count)
        length = 1 + 1 + len(data)
        header = struct.pack(">HHHBB", transaction_id, protocol_id, length, self._slave_id, function_code)
        return header + data

    def _build_write_single_request(self, address: int, value: int) -> bytes:
        transaction_id = self._get_next_transaction_id()
        protocol_id = 0
        data = struct.pack(">HH", address, value & 0xFFFF)
        length = 1 + 1 + len(data)
        header = struct.pack(">HHHBB", transaction_id, protocol_id, length, self._slave_id, FC_WRITE_SINGLE_REGISTER)
        return header + data

    def _parse_modbus_response(self, response: bytes) -> dict | None:
        if len(response) < 9:
            _LOGGER.warning("Response too short: %d bytes", len(response))
            return None
        transaction_id, protocol_id, length = struct.unpack(">HHH", response[:6])
        unit_id = response[6]
        function_code = response[7]
        if len(response) < 6 + length:
            _LOGGER.warning("Incomplete response: expected %d bytes, got %d", 6 + length, len(response))
            return None
        if function_code & 0x80:
            exception_code = response[8] if len(response) > 8 else 0
            _LOGGER.warning("Modbus exception: function=%02x, exception=%02x", function_code, exception_code)
            return None
        if function_code in (FC_READ_HOLDING_REGISTERS, FC_READ_INPUT_REGISTERS):
            byte_count = response[8]
            data = response[9 : 9 + byte_count]
            return {"transaction_id": transaction_id, "unit_id": unit_id, "function_code": function_code, "data": data}
        return {"transaction_id": transaction_id, "unit_id": unit_id, "function_code": function_code, "data": response[8:]}

    async def _send_request(self, request: bytes) -> bytes:
        loop = asyncio.get_running_loop()

        def _sync_send_receive() -> bytes:
            if not self._socket:
                raise ConnectionError("Socket not connected")
            self._socket.settimeout(self._timeout)
            self._socket.sendall(request)
            response = b""
            while True:
                try:
                    chunk = self._socket.recv(1024)
                    if not chunk:
                        break
                    response += chunk
                    if len(response) >= 6:
                        _, _, length = struct.unpack(">HHH", response[:6])
                        if len(response) >= 6 + length:
                            break
                except socket.timeout:
                    break
            return response

        return await loop.run_in_executor(None, _sync_send_receive)

    async def connect(self) -> bool:
        async with self._lock:
            if self._socket is not None:
                return True
            try:
                loop = asyncio.get_running_loop()

                def _sync_connect() -> socket.socket | ssl.SSLSocket:
                    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    sock.settimeout(self._timeout)
                    sock.connect((self._host, self._port))
                    if self._use_tls:
                        context = ssl.create_default_context()
                        context.check_hostname = False
                        context.verify_mode = ssl.CERT_NONE
                        return context.wrap_socket(sock, server_hostname=self._host)
                    return sock

                self._socket = await loop.run_in_executor(None, _sync_connect)
                self._consecutive_errors = 0
                conn_type = "TLS" if self._use_tls else "Plain TCP"
                _LOGGER.info("Connected to Sungrow inverter at %s:%s (%s)", self._host, self._port, conn_type)
                return True
            except Exception as err:
                _LOGGER.error("Failed to connect to Modbus: %s", err)
                self._socket = None
                return False

    async def disconnect(self) -> None:
        async with self._lock:
            if self._socket:
                try:
                    self._socket.close()
                except Exception:
                    pass
                self._socket = None
                _LOGGER.debug("Disconnected from Sungrow inverter")

    async def is_connected(self) -> bool:
        return self._socket is not None

    async def _ensure_connected(self) -> bool:
        if await self.is_connected():
            return True
        return await self.connect()

    async def _force_disconnect(self) -> None:
        if self._socket:
            try:
                self._socket.close()
            except Exception:
                pass
            self._socket = None

    async def _read_register_block(self, function_code: int, protocol_address: int, count: int) -> bytes | None:
        if not await self._ensure_connected():
            return None
        async with self._lock:
            try:
                request = self._build_modbus_request(function_code, protocol_address, count)
                response = await self._send_request(request)
                if not response:
                    _LOGGER.warning("No response for block @%d count=%d", protocol_address, count)
                    self._consecutive_errors += 1
                    if self._consecutive_errors >= self._max_consecutive_errors:
                        await self._force_disconnect()
                    return None
                parsed = self._parse_modbus_response(response)
                if not parsed or "data" not in parsed:
                    self._consecutive_errors += 1
                    if self._consecutive_errors >= self._max_consecutive_errors:
                        await self._force_disconnect()
                    return None
                self._consecutive_errors = 0
                return parsed["data"]
            except (ConnectionError, OSError, socket.timeout) as err:
                _LOGGER.warning("Connection error reading block @%d: %s", protocol_address, err)
                self._consecutive_errors += 1
                await self._force_disconnect()
                return None
            except Exception as err:
                _LOGGER.error("Error reading block @%d: %s", protocol_address, err)
                self._consecutive_errors += 1
                if self._consecutive_errors >= self._max_consecutive_errors:
                    await self._force_disconnect()
                return None
            finally:
                if self._inter_request_delay > 0:
                    await asyncio.sleep(self._inter_request_delay)

    def _parse_register_data(self, data: bytes, count: int, scale: float, signed: bool, data_type: str) -> float | int | str | None:
        if len(data) < count * 2:
            _LOGGER.warning("Invalid data length: expected %d, got %d", count * 2, len(data))
            return None
        try:
            if data_type == "string":
                return data.decode("utf-8", errors="ignore").strip("\x00").strip()
            if data_type in ("u32", "s32") or count == 2:
                high_word = struct.unpack(">H", data[0:2])[0]
                low_word = struct.unpack(">H", data[2:4])[0]
                raw_value = (high_word << 16) | low_word
                if signed or data_type == "s32":
                    if raw_value >= 0x80000000:
                        raw_value -= 0x100000000
            else:
                if signed or data_type == "s16":
                    raw_value = struct.unpack(">h", data[0:2])[0]
                else:
                    raw_value = struct.unpack(">H", data[0:2])[0]
            return raw_value * scale
        except Exception as err:
            _LOGGER.error("Error parsing register data: %s", err)
            return None

    async def read_input_register(self, doc_address: int, count: int = 1, scale: float = 1.0, signed: bool = False, data_type: str = "u16") -> float | int | str | None:
        protocol_address = doc_address - 1
        raw = await self._read_register_block(FC_READ_INPUT_REGISTERS, protocol_address, count)
        if raw is None:
            return None
        return self._parse_register_data(raw, count, scale, signed, data_type)

    async def read_holding_register(self, doc_address: int, count: int = 1, scale: float = 1.0, signed: bool = False, data_type: str = "u16") -> float | int | str | None:
        protocol_address = doc_address - 1
        raw = await self._read_register_block(FC_READ_HOLDING_REGISTERS, protocol_address, count)
        if raw is None:
            return None
        return self._parse_register_data(raw, count, scale, signed, data_type)

    async def write_holding_register(self, doc_address: int, value: int) -> bool:
        if not await self._ensure_connected():
            return False
        protocol_address = doc_address - 1
        async with self._lock:
            try:
                request = self._build_write_single_request(protocol_address, value)
                response = await self._send_request(request)
                if not response:
                    _LOGGER.warning("No response for write @%d", doc_address)
                    return False
                parsed = self._parse_modbus_response(response)
                ok = parsed is not None and not (parsed.get("function_code", 0) & 0x80)
                if ok:
                    _LOGGER.info("Wrote holding register %d = %d", doc_address, value)
                return ok
            except Exception as err:
                _LOGGER.error("Error writing register %d: %s", doc_address, err)
                await self._force_disconnect()
                return False
            finally:
                if self._inter_request_delay > 0:
                    await asyncio.sleep(self._inter_request_delay)

    async def read_all_data(self) -> dict[str, Any]:
        data: dict[str, Any] = {}
        for key, reg_config in MODBUS_REGISTERS.items():
            value = await self.read_input_register(
                doc_address=reg_config["address"],
                count=reg_config["count"],
                scale=reg_config["scale"],
                signed=reg_config.get("signed", False),
                data_type=reg_config.get("type", "u16"),
            )
            if value is not None:
                if key == "running_state":
                    data[key] = RUNNING_STATES.get(int(value), f"Unknown ({int(value)})")
                elif isinstance(value, float):
                    data[key] = round(value, 2)
                else:
                    data[key] = value

        clock_parts = {}
        for key, reg_config in MODBUS_HOLDING_REGISTERS.items():
            value = await self.read_holding_register(
                doc_address=reg_config["address"],
                count=reg_config["count"],
                scale=reg_config["scale"],
                signed=reg_config.get("signed", False),
                data_type=reg_config.get("type", "u16"),
            )
            if value is not None:
                clock_parts[key] = int(value)

        if all(k in clock_parts for k in [
            "system_clock_year", "system_clock_month", "system_clock_day",
            "system_clock_hour", "system_clock_minute", "system_clock_second"
        ]):
            data["system_clock"] = (
                f"{clock_parts['system_clock_year']:04d}-"
                f"{clock_parts['system_clock_month']:02d}-"
                f"{clock_parts['system_clock_day']:02d} "
                f"{clock_parts['system_clock_hour']:02d}:"
                f"{clock_parts['system_clock_minute']:02d}:"
                f"{clock_parts['system_clock_second']:02d}"
            )

        _LOGGER.debug("Read Modbus data: %s", data)
        return data

    async def test_connection(self) -> bool:
        try:
            if not await self.connect():
                return False
            value = await self.read_input_register(doc_address=4990, count=10, data_type="string")
            if value:
                _LOGGER.info("Connected to inverter with serial: %s", value)
                return True
            return False
        except Exception as err:
            _LOGGER.error("Connection test failed: %s", err)
            return False

    async def reboot_inverter(self) -> bool:
        """Soft reboot of inverter power stage: stop (206) then start (207) on holding reg 5006."""
        _LOGGER.warning("Sending inverter stop (206) then start (207) via Modbus")
        ok_stop = await self.write_holding_register(5006, 206)
        await asyncio.sleep(2.0)
        ok_start = await self.write_holding_register(5006, 207)
        return ok_stop and ok_start
