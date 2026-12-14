"""Local (cloud-free) mode for Absaar/GT800TL inverters.

The inverter's WiFi datalogger normally pushes data to the vendor cloud via a
raw TCP connection. In local mode this integration runs that TCP server itself:
the datalogger is pointed at the Home Assistant host and the integration
decodes the proprietary protocol directly. No cloud account, no tokens, no
stale morning data.

Protocol (reverse engineered): frames start with magic 0xEA91, byte 4-5 hold
the payload length (big endian, excluding the 6 byte header). The datalogger
sends a LOGIN frame (19 bytes) on connect; we answer with a query frame and it
replies with a 164 byte DATA frame containing the measurements at fixed
offsets. We re-query every poll_delay seconds.
"""

import asyncio
import ipaddress
import logging
import re
import socket
import struct
import time
from urllib.parse import urlparse

import homeassistant.util.dt as dt_util
import requests
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later
from requests.auth import HTTPBasicAuth

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

MAGIC = bytes.fromhex("ea91")
DATA_LEN = 164
LOGIN_LEN = 19
QUERY_SUFFIX = bytes.fromhex("000000000000000811040000003c8bf2")
# Anything larger than this in the length field is a corrupt frame.
MAX_FRAME_LEN = 1024

# The datalogger's WiFi link is often weak: HTTP responses break off midway
# and the TCP tunnel drops and reconnects. Retry HTTP reads, and keep entities
# available for a grace period so quick reconnects don't flap them.
HTTP_ATTEMPTS = 3
HTTP_RETRY_WAIT = 10
OFFLINE_GRACE = 90

# Re-pointing restarts the datalogger. If it shows a foreign destination again
# afterwards, something else (the inverter's own controller, the vendor app)
# keeps overwriting the setting, and restarting it on every check would only
# knock it offline over and over. Double the wait between attempts instead, up
# to this cap; the attempt counter starts over after twice that long without
# a re-point (e.g. the one legitimate reset per morning).
REPOINT_BACKOFF_MAX = 3600

# offset in the DATA frame -> (key, divisor)
FIELDS = {
    44: ("pv1_voltage", 10),
    46: ("pv2_voltage", 10),
    52: ("ac_voltage", 10),
    58: ("pv1_current", 10),
    60: ("pv2_current", 10),
    # uint16 / 10 -> wraps at 6553.5 kWh; the register on the wire is only
    # 16 bit as far as known.
    66: ("total_energy", 10),
    68: ("ac_frequency", 100),
    78: ("pv1_power", 1),
    82: ("pv2_power", 1),
    90: ("ac_power", 1),
}

# The settings page holds the current values as JavaScript variables, e.g.
# var net_setting_ip = "192.168.1.10";
SETTING_RE = re.compile(r'var net_setting_(\w+)\s*=\s*"([^"]*)"')
# Settings the save request sends back unchanged. Each must be read from the
# page; if one is missing, nothing is written.
KEPT_SETTINGS = {
    "to": "connection timeout",
    "pro": "protocol",
    "cs": "client/server mode",
}


class _Rejected(Exception):
    """The connection is not from this entry's datalogger."""


class AbsaarLocalHub:
    """TCP server the inverter datalogger connects to, plus optional IP-keeper."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        port: int,
        serial: str,
        poll_delay: int,
        datalogger_url: str,
        datalogger_username: str,
        datalogger_password: str,
        listener_ip: str,
        ip_check_interval: int,
        datalogger_ip: str = "",
    ) -> None:
        """Initialize the hub."""
        self._hass = hass
        self._entry_id = entry_id
        self._port = port
        self._poll_delay = max(int(poll_delay), 1)
        url = (datalogger_url or "").strip().rstrip("/")
        if url and not url.startswith(("http://", "https://")):
            url = f"http://{url}"
        self._datalogger_url = url
        self._datalogger_username = datalogger_username
        self._datalogger_password = datalogger_password
        self._listener_ip = (listener_ip or "").strip()
        self._ip_check_interval = max(int(ip_check_interval), 30)
        # Only the datalogger may connect: the address set or learned for it,
        # and the host of its web address.
        self._datalogger_ip = (datalogger_ip or "").strip()
        self._datalogger_host = urlparse(url).hostname if url else None
        self._rejected: set[tuple[str | None, str]] = set()

        self.serial = (serial or "").strip()
        self.data: dict[str, float] = {}
        self.online = False
        self.last_seen = None

        self._server: asyncio.Server | None = None
        self._ip_task: asyncio.Task | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._offline_timer = None
        self._check_failures = 0
        self._verified_target: str | None = None
        self._unset_target_warned: str | None = None
        self._skip_warned: str | None = None
        self._repoint_count = 0
        self._last_repoint = 0.0
        # Set by __init__: called (in the event loop) with the serial and the
        # datalogger address when either is learned for the first time, so
        # they can be stored and unique IDs anchored to the hardware.
        self.on_identity = None

    @property
    def signal(self) -> str:
        """Dispatcher signal name for entity updates."""
        return f"{DOMAIN}_{self._entry_id}_update"

    @property
    def port(self) -> int:
        """TCP port the hub listens on."""
        return self._port

    async def async_start(self) -> None:
        """Start the TCP server and, if configured, the datalogger IP-keeper."""
        self._server = await asyncio.start_server(
            self._handle_client, "0.0.0.0", self._port
        )
        _LOGGER.info("Absaar local mode listening on TCP port %s", self._port)
        if self._datalogger_url:
            self._ip_task = self._hass.async_create_background_task(
                self._ip_check_loop(), f"{DOMAIN} datalogger IP check {self._port}"
            )

    async def async_stop(self) -> None:
        """Stop the server and background tasks."""
        self._cancel_offline_timer()
        if self._ip_task:
            self._ip_task.cancel()
            self._ip_task = None
        if self._writer is not None:
            self._writer.close()
            self._writer = None
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    # ── TCP handling ─────────────────────────────────────────────────────────

    async def _allowed_ips(self) -> set[str]:
        """Addresses the datalogger may connect from (empty: not known yet)."""
        allowed = {self._datalogger_ip} if self._datalogger_ip else set()
        host = self._datalogger_host
        if host:
            try:
                allowed.add(str(ipaddress.ip_address(host)))
            except ValueError:
                try:
                    _, _, ips = await self._hass.async_add_executor_job(
                        socket.gethostbyname_ex, host
                    )
                except OSError as err:
                    _LOGGER.debug("Cannot resolve datalogger host %s: %s", host, err)
                else:
                    allowed.update(ips)
            # Something must be allowed once a web address is set, so an
            # unresolvable host doesn't fall back to accepting anyone.
            allowed.add(host)
        return allowed

    def _reject(self, peer_ip: str | None, reason: str) -> None:
        """Log a refused connection once per address and reason."""
        if (peer_ip, reason) in self._rejected:
            _LOGGER.debug("Refused connection from %s: %s", peer_ip, reason)
            return
        self._rejected.add((peer_ip, reason))
        _LOGGER.warning(
            "Refused connection from %s on port %s: %s", peer_ip, self._port, reason
        )

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        peer = writer.get_extra_info("peername")
        peer_ip = peer[0] if peer else None
        allowed = await self._allowed_ips()
        if allowed and peer_ip not in allowed:
            self._reject(
                peer_ip,
                f"only {', '.join(sorted(allowed))} is accepted. If the datalogger "
                "got a new address, update it under Configure on the integration "
                "entry",
            )
            writer.close()
            return
        _LOGGER.debug("Datalogger connected from %s", peer)

        # The datalogger only ever holds one session; a new connection means
        # the old one is dead, so drop it instead of polling twice in parallel.
        if self._writer is not None:
            self._writer.close()
        self._writer = writer

        buf = b""
        # Generous on purpose: a weak WiFi link may stall for a while without
        # being dead, and TCP retransmits bridge short dropouts.
        data_timeout = max(self._poll_delay + 30, 60)
        # Short first wait: some firmware sends no login frame and expects
        # the server to query first.
        timeout = 15
        proactive_sent = False
        try:
            while True:
                try:
                    chunk = await asyncio.wait_for(reader.read(1024), timeout=timeout)
                except TimeoutError:
                    if not proactive_sent:
                        proactive_sent = True
                        timeout = data_timeout
                        _LOGGER.debug("No login from %s, querying proactively", peer)
                        writer.write(self._build_query())
                        await writer.drain()
                        continue
                    _LOGGER.debug("Datalogger %s timed out", peer)
                    break
                if not chunk:
                    _LOGGER.debug("Datalogger %s disconnected", peer)
                    break
                timeout = data_timeout
                buf += chunk
                buf = await self._process_buffer(buf, writer, peer_ip)
        except _Rejected as err:
            self._reject(peer_ip, str(err))
        except OSError as err:
            _LOGGER.debug("Connection error from %s: %s", peer, err)
        finally:
            if self._writer is writer:
                self._writer = None
                # Don't flap entities on a quick reconnect; go offline only
                # if no data arrives within the grace period.
                self._schedule_offline()
            writer.close()

    async def _process_buffer(
        self, buf: bytes, writer: asyncio.StreamWriter, peer_ip: str | None = None
    ) -> bytes:
        """Extract and handle all complete frames in the buffer."""
        while len(buf) >= 6:
            if buf[:2] != MAGIC:
                idx = buf.find(MAGIC)
                buf = buf[idx:] if idx != -1 else b""
                continue

            frame_len = struct.unpack_from(">H", buf, 4)[0] + 6
            if frame_len > MAX_FRAME_LEN:
                # Corrupt length field; resync on the next magic marker.
                buf = buf[2:]
                continue
            if len(buf) < frame_len:
                break

            frame = buf[:frame_len]
            buf = buf[frame_len:]
            cmd = frame[6] if len(frame) > 6 else 0
            subcmd = frame[7] if len(frame) > 7 else 0

            if cmd == 0x01 and subcmd == 0x01 and len(frame) == LOGIN_LEN:
                reported = frame[8:18].decode("ascii", errors="replace").rstrip("\x00")
                self._check_identity(reported, peer_ip)
                _LOGGER.debug("Login from serial %s, sending query", self.serial)
                writer.write(self._build_query())
                await writer.drain()

            elif cmd == 0x01 and subcmd == 0x02 and len(frame) == DATA_LEN:
                serial = frame[8:18].decode("ascii", errors="replace").rstrip("\x00")
                self._check_identity(serial, peer_ip)
                self._handle_data_frame(frame)
                await asyncio.sleep(self._poll_delay)
                writer.write(self._build_query())
                await writer.drain()

            else:
                _LOGGER.debug(
                    "Unknown frame (%s bytes, cmd=%02X sub=%02X)",
                    len(frame),
                    cmd,
                    subcmd,
                )
        return buf

    def _check_identity(self, serial: str, peer_ip: str | None) -> None:
        """Accept frames only from this entry's inverter.

        The serial is learned once and then fixed: a frame reporting another
        serial ends the connection instead of re-anchoring the entities. The
        datalogger's address is learned with the first valid frame when no
        address was set.
        """
        if serial and self.serial and serial != self.serial:
            raise _Rejected(
                f"it reports inverter serial {serial}, this entry belongs to "
                f"{self.serial}"
            )
        learned = False
        if serial and not self.serial:
            self.serial = serial
            learned = True
        if peer_ip and not self._datalogger_ip and not self._datalogger_host:
            self._datalogger_ip = peer_ip
            learned = True
        if learned and self.on_identity is not None:
            self.on_identity(self.serial, self._datalogger_ip)

    def _handle_data_frame(self, frame: bytes) -> None:
        for offset, (key, divisor) in FIELDS.items():
            self.data[key] = struct.unpack_from(">H", frame, offset)[0] / divisor
        self.data["pv_total_power"] = self.data.get("pv1_power", 0) + self.data.get(
            "pv2_power", 0
        )
        self.last_seen = dt_util.utcnow()
        self._cancel_offline_timer()
        self._set_online(True)
        self._notify()

    def _build_query(self) -> bytes:
        serial_bytes = self.serial.encode("ascii")[:10].ljust(10, b"\x00")
        return (
            MAGIC
            + b"\x00\x01"
            + b"\x00\x1c"
            + b"\x01\x02"
            + serial_bytes
            + QUERY_SUFFIX
        )

    @callback
    def _set_online(self, online: bool) -> None:
        if self.online != online:
            self.online = online
            self._notify()

    @callback
    def _schedule_offline(self) -> None:
        self._cancel_offline_timer()
        self._offline_timer = async_call_later(
            self._hass, OFFLINE_GRACE, self._went_offline
        )

    @callback
    def _went_offline(self, _now) -> None:
        self._offline_timer = None
        self._set_online(False)

    @callback
    def _cancel_offline_timer(self) -> None:
        if self._offline_timer is not None:
            self._offline_timer()
            self._offline_timer = None

    @callback
    def _notify(self) -> None:
        async_dispatcher_send(self._hass, self.signal)

    # ── Datalogger IP-keeper ─────────────────────────────────────────────────
    # Optional: checks the datalogger's web UI and re-points its destination
    # IP at the Home Assistant host if the vendor app or a reset changed it.

    async def _ip_check_loop(self) -> None:
        while True:
            # Wait first: right after a (re)start the datalogger has not
            # connected yet, and its destination is probably fine.
            await asyncio.sleep(self._ip_check_interval)
            # While the datalogger is connected its target is evidently
            # correct — and the HF-LPT230's tiny web server usually stops
            # answering while its TCP tunnel is busy, so probing it now would
            # only produce noise. Check only while we get no data.
            if self.online:
                _LOGGER.debug("Datalogger connected, skipping IP check")
                continue
            try:
                await self._hass.async_add_executor_job(self._check_datalogger_target)
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001 - keep the loop alive
                # The datalogger is off every night and its WiFi link is weak:
                # report an outage once, and once when it is reachable again.
                self._check_failures += 1
                if self._check_failures == 1:
                    _LOGGER.info("Datalogger web interface not reachable: %s", err)
                else:
                    _LOGGER.debug("Datalogger IP check failed: %s", err)
            else:
                if self._check_failures:
                    _LOGGER.info("Datalogger web interface reachable again")
                self._check_failures = 0

    def _check_datalogger_target(self) -> None:
        auth = HTTPBasicAuth(self._datalogger_username, self._datalogger_password)
        # The module's web server is slow and its WiFi link weak: responses
        # time out or break off midway (IncompleteRead). Retry a few times —
        # against a flaky link retries help where longer timeouts cannot.
        resp = None
        last_err = None
        for attempt in range(1, HTTP_ATTEMPTS + 1):
            try:
                resp = requests.get(
                    f"{self._datalogger_url}/port_en.html", auth=auth, timeout=60
                )
                break
            except requests.exceptions.RequestException as err:
                last_err = err
                _LOGGER.debug(
                    "Settings page attempt %s/%s failed: %s",
                    attempt,
                    HTTP_ATTEMPTS,
                    err,
                )
                if attempt < HTTP_ATTEMPTS:
                    time.sleep(HTTP_RETRY_WAIT)
        if resp is None:
            raise last_err
        if resp.status_code != 200:
            _LOGGER.warning(
                "Datalogger settings page returned HTTP %s, skipping IP check",
                resp.status_code,
            )
            return

        settings = dict(SETTING_RE.findall(resp.text))
        current = settings.get("ip")
        if not current:
            # Never rewrite blindly: an unparseable page (login redirect,
            # firmware variant) must not trigger a reconfigure/restart loop.
            _LOGGER.warning(
                "Could not parse datalogger settings page, skipping IP check"
            )
            return
        current_port = settings.get("port", str(self._port))

        # Only an address the user entered is ever written to the datalogger.
        target = self._listener_ip
        if not target:
            if current != self._unset_target_warned:
                self._unset_target_warned = current
                _LOGGER.warning(
                    "Datalogger sends its data to %s:%s. To let the integration "
                    "correct this, set the Home Assistant IP for the datalogger "
                    "under Configure (this host is probably %s)",
                    current,
                    current_port,
                    self._detect_listener_ip() or "unknown",
                )
            return

        if current == target and current_port == str(self._port):
            if self._verified_target != current:
                self._verified_target = current
                _LOGGER.info(
                    "Datalogger destination verified: %s:%s", current, self._port
                )
            else:
                _LOGGER.debug("Datalogger destination IP is correct (%s)", current)
            return

        self._verified_target = None
        # Only what was read is written back. Without every kept setting, or
        # when the datalogger is not a TCP client (the only mode local mode
        # works with), nothing is written and it is not restarted.
        missing = [name for key, name in KEPT_SETTINGS.items() if not settings.get(key)]
        if missing:
            skip = f"does not show the {', '.join(missing)}"
        elif (settings["pro"], settings["cs"]) != ("TCP", "CLIENT"):
            skip = f"shows {settings['pro']} {settings['cs']} instead of TCP client"
        else:
            skip = None
        if skip:
            if skip != self._skip_warned:
                self._skip_warned = skip
                _LOGGER.warning(
                    "Datalogger points at %s:%s, but its settings page %s, so "
                    "it is not re-pointed (nothing written, no restart). Set "
                    "the destination %s:%s in its web interface instead",
                    current,
                    current_port,
                    skip,
                    target,
                    self._port,
                )
            return
        self._skip_warned = None
        wait = self._repoint_wait()
        if wait > 0:
            _LOGGER.debug(
                "Datalogger points at %s:%s, next re-point attempt in %ss",
                current,
                current_port,
                int(wait),
            )
            return
        if self._repoint_count:
            _LOGGER.warning(
                "Datalogger points at %s:%s again after %s re-point attempt(s): "
                "something keeps resetting it, so further attempts are spaced "
                "out instead of restarting it on every check",
                current,
                current_port,
                self._repoint_count,
            )
        self._repoint_count += 1
        self._last_repoint = time.monotonic()
        _LOGGER.warning(
            "Datalogger points at %s:%s, re-pointing to %s:%s and restarting it",
            current,
            current_port,
            target,
            self._port,
        )
        headers = {
            "Referer": f"{self._datalogger_url}/port_en.html",
            "Content-Type": "application/x-www-form-urlencoded",
        }
        # Only the destination changes; everything else is sent back as read.
        resp = requests.post(
            f"{self._datalogger_url}/do_cmd_en.html",
            data={
                "net_setting_pro": settings["pro"],
                "net_setting_cs": settings["cs"],
                # The form's combined protocol/mode field.
                "net_setting_pro_sel": settings["pro"] + settings["cs"],
                "net_setting_port": str(self._port),
                "net_setting_ip": target,
                "net_setting_to": settings["to"],
            },
            auth=auth,
            headers=headers,
            timeout=60,
        )
        if resp.status_code != 200:
            _LOGGER.warning(
                "Datalogger did not accept the new destination (HTTP %s), "
                "not restarting it",
                resp.status_code,
            )
            return
        time.sleep(2)
        # The web UI posts the restart to success_en.html (captured from a
        # real browser session). Posting it to do_cmd_en.html returns 200
        # but the saved settings don't survive the reboot.
        requests.post(
            f"{self._datalogger_url}/success_en.html",
            data={"HF_PROCESS_CMD": "RESTART"},
            auth=auth,
            headers={
                **headers,
                "Referer": f"{self._datalogger_url}/do_cmd_en.html",
            },
            timeout=60,
        )

    def _repoint_wait(self) -> float:
        """Seconds until the next re-point attempt is allowed (0 = now)."""
        if not self._repoint_count:
            return 0
        since = time.monotonic() - self._last_repoint
        if since > 2 * REPOINT_BACKOFF_MAX:
            # Long quiet since the last attempt: a new incident, not a revert.
            self._repoint_count = 0
            return 0
        backoff = min(
            self._ip_check_interval * 2 ** (self._repoint_count - 1),
            REPOINT_BACKOFF_MAX,
        )
        return max(backoff - since, 0)

    def _detect_listener_ip(self) -> str | None:
        """Find the local IP the datalogger can reach us on."""
        host = urlparse(self._datalogger_url).hostname
        if not host:
            return None
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect((host, 80))
            return sock.getsockname()[0]
        except OSError:
            return None
        finally:
            sock.close()
