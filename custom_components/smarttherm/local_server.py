"""Local TCP server and UDP discovery for SmartTherm (OCStat / HF-LPD100E) thermostats."""
from __future__ import annotations

import asyncio
from datetime import datetime
import logging
import socket
from typing import Any, Callable

_LOGGER = logging.getLogger(__name__)

LOCAL_TCP_PORT = 8805
HF_DISCOVERY_PORT = 48899
HF_DISCOVERY_MSG = b"HF-A11ASSISTHREAD"

# Optional MAC -> device_id/name defaults (populated dynamically via ConfigEntry device_map)
DEFAULT_MAC_TO_DEVICE_ID: dict[str, str] = {}
DEFAULT_MAC_TO_NAME: dict[str, str] = {}


def get_local_ip() -> str | None:
    """Determine the primary local LAN IPv4 address of this host."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.168.1.1", 80))
            return s.getsockname()[0]
    except Exception:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("8.8.8.8", 80))
                return s.getsockname()[0]
        except Exception:
            return None


def _build_ack_frame(mac_bytes: bytes, cmd_hi: int, cmd_lo: int, ack_byte: int) -> bytes:
    """Build 20-byte server ACK + time-sync frame (0x0001 or 0x0101)."""
    now = datetime.now()
    yy = now.year % 100
    return bytes([
        0x53, 0x14, cmd_hi, cmd_lo, 0x4F,
        *mac_bytes,
        ack_byte, 0x03,
        yy, now.month, now.day, now.hour, now.minute, now.second,
        0x00,
    ])


def _build_command_frame(mac_bytes: bytes, work_mode: int, temp_x2: int) -> bytes:
    """Build 20-byte command frame (0x0101 0x46) to set mode and target temperature."""
    return bytes([
        0x53, 0x14, 0x01, 0x01, 0x46,
        *mac_bytes,
        work_mode & 0xFF,
        temp_x2 & 0xFF,
        0x00, 0x00, 0x00, 0x00,
        0x85, 0x35, 0x53,
    ])


class SmartThermLocalServer:
    """Manages local TCP connections from HF-LPD100E thermostats and UDP LAN discovery."""

    def __init__(
        self,
        port: int = LOCAL_TCP_PORT,
        on_state_update: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> None:
        """Initialize the local TCP server."""
        self.port = port
        self._on_state_update = on_state_update
        self._server: asyncio.AbstractServer | None = None
        self._writers: dict[str, asyncio.StreamWriter] = {}
        self._states: dict[str, dict[str, Any]] = {}
        self._discovered_ips: dict[str, str] = {}

    async def async_start(self) -> None:
        """Start listening for incoming thermostat TCP connections."""
        if self._server is not None:
            return
        self._server = await asyncio.start_server(
            self._handle_client, "0.0.0.0", self.port
        )
        _LOGGER.info("SmartTherm local TCP server listening on port %s", self.port)

    async def async_stop(self) -> None:
        """Stop the local TCP server and close active client sockets."""
        for writer in list(self._writers.values()):
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass
        self._writers.clear()

        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    def get_state(self, mac: str) -> dict[str, Any] | None:
        """Return latest local state dict for a given normalized MAC."""
        return self._states.get(mac.lower())

    def get_all_states(self) -> dict[str, dict[str, Any]]:
        """Return all locally tracked thermostat states keyed by MAC."""
        return dict(self._states)

    def is_connected(self, mac: str) -> bool:
        """Return True if the thermostat currently has an open local TCP socket."""
        writer = self._writers.get(mac.lower())
        return writer is not None and not writer.is_closing()

    async def async_send_command(self, mac: str, work_mode: int, temp_x10: int) -> bool:
        """Send a mode + temperature command directly to the thermostat over local TCP."""
        mac_clean = mac.lower()
        writer = self._writers.get(mac_clean)
        if writer is None or writer.is_closing():
            return False

        mac_bytes = bytes.fromhex(mac_clean)
        temp_x2 = int(round(temp_x10 / 5.0))
        frame = _build_command_frame(mac_bytes, work_mode, temp_x2)

        try:
            writer.write(frame)
            await writer.drain()
            # Optimistic local update until 0x0103 confirmation arrives
            state = self._states.setdefault(mac_clean, {"mac": mac_clean})
            state["work_mode"] = str(work_mode)
            state["current_temprature"] = str(temp_x2 * 5)
            state["online"] = True
            state["local_connected"] = True
            if work_mode == 4:
                state["th_work"] = "0"
            if self._on_state_update:
                self._on_state_update(mac_clean, dict(state))
            return True
        except Exception as err:
            _LOGGER.warning("Failed to send local TCP command to %s: %s", mac_clean, err)
            self._writers.pop(mac_clean, None)
            return False

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """Handle a persistent TCP connection from a thermostat."""
        peer = writer.get_extra_info("peername")
        _LOGGER.debug("SmartTherm local client connected from %s", peer)
        buf = bytearray()
        client_mac: str | None = None

        try:
            while True:
                chunk = await reader.read(1024)
                if not chunk:
                    break
                buf.extend(chunk)

                while len(buf) >= 2:
                    if buf[0] != 0x53:
                        idx = buf.find(b"\x53")
                        if idx == -1:
                            buf.clear()
                            break
                        del buf[:idx]
                        if len(buf) < 2:
                            break

                    frame_len = buf[1]
                    if frame_len < 11 or frame_len > 128:
                        del buf[:1]
                        continue
                    if len(buf) < frame_len:
                        break

                    frame = bytes(buf[:frame_len])
                    del buf[:frame_len]

                    if (sum(frame[:-1]) & 0xFF) != frame[-1]:
                        _LOGGER.debug("Ignoring frame with invalid checksum: %s", frame.hex())
                        continue

                    client_mac = await self._process_frame(frame, writer) or client_mac
        except asyncio.CancelledError:
            raise
        except Exception as err:
            _LOGGER.debug("SmartTherm client %s disconnected: %s", peer, err)
        finally:
            if client_mac and self._writers.get(client_mac) is writer:
                self._writers.pop(client_mac, None)
                if client_mac in self._states:
                    self._states[client_mac]["local_connected"] = False
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def _process_frame(
        self, frame: bytes, writer: asyncio.StreamWriter
    ) -> str | None:
        """Decode a validated 0x53 frame, send ACK, and update local state."""
        cmd_hi, cmd_lo, sub = frame[2], frame[3], frame[4]
        mac_bytes = frame[5:11]
        mac = mac_bytes.hex().lower()

        self._writers[mac] = writer
        state = self._states.setdefault(mac, {"mac": mac})
        state["online"] = True
        state["local_connected"] = True
        state["last_local_seen"] = datetime.now().isoformat(timespec="seconds")

        if cmd_hi == 0x00 and cmd_lo == 0x04 and len(frame) >= 24:
            # Periodic status frame: byte 22 is room temp * 10
            room_temp_x10 = frame[22]
            state["inside_temparature"] = str(room_temp_x10)
            ack = _build_ack_frame(mac_bytes, 0x00, 0x01, 0x20)
            writer.write(ack)
            await writer.drain()
        elif cmd_hi == 0x01 and cmd_lo == 0x03:
            if sub == 0x26 and len(frame) >= 13:
                # Mode / target temp confirmation frame
                work_mode = frame[11]
                temp_x2 = frame[12]
                state["work_mode"] = str(work_mode)
                state["current_temprature"] = str(temp_x2 * 5)
                if work_mode == 4:
                    state["th_work"] = "0"
                ack = _build_ack_frame(mac_bytes, 0x01, 0x01, 0x26)
                writer.write(ack)
                await writer.drain()
            elif sub == 0x2F:
                ack = _build_ack_frame(mac_bytes, 0x01, 0x01, 0x2F)
                writer.write(ack)
                await writer.drain()
        elif cmd_hi == 0x00 and cmd_lo == 0x03:
            ack = _build_ack_frame(mac_bytes, 0x00, 0x01, frame[11] if len(frame) > 11 else 0x55)
            writer.write(ack)
            await writer.drain()

        if self._on_state_update:
            self._on_state_update(mac, dict(state))
        return mac

    async def async_discover_and_provision(self) -> dict[str, str]:
        """Broadcast UDP 48899 to find HF-LPD100E thermostats and ensure SOCKB points here."""
        ha_ip = get_local_ip()
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self._discover_sync, ha_ip)

    def _discover_sync(self, ha_ip: str | None) -> dict[str, str]:
        """Blocking UDP broadcast discovery and optional SOCKB auto-provisioning."""
        found: dict[str, str] = {}
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                s.settimeout(1.5)
                s.sendto(HF_DISCOVERY_MSG, ("255.255.255.255", HF_DISCOVERY_PORT))
                while True:
                    try:
                        data, _ = s.recvfrom(1024)
                    except socket.timeout:
                        break
                    parts = data.decode(errors="ignore").strip().split(",")
                    if len(parts) >= 3 and "HF-LPD100" in parts[2]:
                        ip, mac = parts[0].strip(), parts[1].strip().lower()
                        found[mac] = ip
                        self._discovered_ips[mac] = ip
        except Exception as err:
            _LOGGER.debug("SmartTherm UDP discovery error: %s", err)
            return found

        if not ha_ip:
            return found

        expected_sockb = f"TCP,{self.port},{ha_ip}"
        for mac, ip in found.items():
            self._ensure_sockb_sync(ip, mac, expected_sockb)

        return found

    def _ensure_sockb_sync(self, ip: str, mac: str, expected_sockb: str) -> None:
        """Ensure an OCStat HF-LPD100E module has SOCKB pointing to Home Assistant."""
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as u:
                u.settimeout(1.5)
                u.sendto(HF_DISCOVERY_MSG, (ip, HF_DISCOVERY_PORT))
                u.recvfrom(1024)
                u.sendto(b"+ok", (ip, HF_DISCOVERY_PORT))

                u.sendto(b"AT+NETP\r", (ip, HF_DISCOVERY_PORT))
                netp = u.recvfrom(1024)[0].decode(errors="ignore").strip()
                if "ocstat-thermostat.com" not in netp:
                    u.sendto(b"AT+Q\r", (ip, HF_DISCOVERY_PORT))
                    return

                u.sendto(b"AT+SOCKB\r", (ip, HF_DISCOVERY_PORT))
                sockb = u.recvfrom(1024)[0].decode(errors="ignore").strip()
                if expected_sockb in sockb:
                    u.sendto(b"AT+Q\r", (ip, HF_DISCOVERY_PORT))
                    return

                _LOGGER.info(
                    "Provisioning SmartTherm %s (%s) AT+SOCKB=%s",
                    mac,
                    ip,
                    expected_sockb,
                )
                u.sendto(f"AT+SOCKB={expected_sockb}\r".encode(), (ip, HF_DISCOVERY_PORT))
                resp = u.recvfrom(1024)[0].decode(errors="ignore").strip()
                if "+ok" in resp:
                    u.sendto(b"AT+Z\r", (ip, HF_DISCOVERY_PORT))
                else:
                    u.sendto(b"AT+Q\r", (ip, HF_DISCOVERY_PORT))
        except Exception as err:
            _LOGGER.debug("SmartTherm SOCKB check failed for %s (%s): %s", mac, ip, err)
