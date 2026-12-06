"""Bluetooth LE side: find, connect, and keep connected one or more Simionic bezels."""
from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass, field
from typing import Callable

from bleak import BleakClient, BleakScanner
from bleak.exc import BleakError

from .config import BezelSettings, KnownDevices, ROLES
from .console import Console

log = logging.getLogger("xpbridge.ble")


SYNC_BYTE = 0xCD          # sent by the bezel after replaying stored input on connect
SYNC_TIMEOUT_SEC = 1.0    # accept input anyway if 0xCD hasn't arrived by then


def level_to_byte(level: int) -> int:
    """Backlight level 0 (off) ... 4 (full) -> byte the bezel expects (0x40 off ... 0x00 full)."""
    return (4 - max(0, min(4, level))) * 0x10


@dataclass
class Bezel:
    address: str
    name: str
    role: str
    client: BleakClient | None = None
    connected: bool = False
    lost: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task | None = None
    blinking: bool = False
    synced_at: float = 0.0      # when input after (re)connect starts counting

    @property
    def label(self) -> str:
        return f"{self.role} ({self.name or 'bezel'} {self.address})"


class BezelManager:
    def __init__(self, settings: BezelSettings, known: KnownDevices, console: Console,
                 on_packet: Callable[[str, str, bytes], None],
                 on_lost: Callable[[str], None],
                 backlight: Callable[[], int]):
        self.s = settings
        self.known = known
        self.console = console
        self.on_packet = on_packet
        self.on_lost = on_lost
        self.backlight = backlight          # current target backlight byte
        self.bezels: dict[str, Bezel] = {}
        self.echo_raw = False
        self._radio_lock = asyncio.Lock()   # Windows BLE is happier doing one scan/connect at a time
        self._seen: dict[str, object] = {}  # address -> BLEDevice from the last scan
        self._scan_task: asyncio.Task | None = None  # scan shared by bezels that are out of range

    # ------------------------------------------------------------ discovery
    async def scan(self, expect: set[str] = frozenset(), min_sec: float = 3.0,
                   any_of: bool = False) -> dict[str, str]:
        """Return {address: name} of bezels in range (name filter or known address).

        Stops early (after min_sec) once every address in `expect` has been seen,
        or with any_of, once any of them has.
        """
        needle = self.s.name_filter.lower()
        names: dict[str, str] = {}

        def seen(dev, adv) -> None:
            address = dev.address.upper()
            name = adv.local_name or dev.name or names.get(address, "")
            if (needle and needle in name.lower()) or self.known.get(address):
                names[address] = name
                self._seen[address] = dev

        loop = asyncio.get_running_loop()
        async with self._radio_lock:
            async with BleakScanner(seen):
                start = loop.time()
                while loop.time() - start < self.s.scan_timeout_sec:
                    await asyncio.sleep(0.25)
                    seen_enough = (expect & names.keys()) if any_of else (expect <= names.keys())
                    if expect and seen_enough and loop.time() - start >= min_sec:
                        break
        return names

    async def start(self) -> None:
        """Connect known auto-reconnect bezels, or look for new ones if there are none."""
        auto = {d.address for d in self.known.devices.values() if d.auto_reconnect and d.role in ROLES}
        if not auto:
            await self.discover_new()
            return
        log.info("[BLE] Known bezels: %s  ([R] scans for new ones)", ", ".join(
            f"{self.known.get(a).role} {a}" for a in sorted(auto)))
        # Each bezel connects as soon as it is seen; they share one scan meanwhile
        for address in sorted(auto):
            d = self.known.get(address)
            self._add(d.address, d.name, d.role)

    async def discover_new(self, expect: set[str] = frozenset()) -> None:
        log.info("[BLE] Scanning for '%s' bezels...", self.s.name_filter)
        try:
            found = await self.scan(expect)
        except (BleakError, OSError) as e:
            log.error("[BLE] Scan failed: %s (is Bluetooth switched on?)", e)
            return
        for address in expect & found.keys():
            if address not in self.bezels:
                d = self.known.get(address)
                self._add(address, found[address] or d.name, d.role)
        new = {a: n for a, n in found.items() if a not in self.bezels}
        if not found:
            log.info("[BLE] No bezels found in range. Known bezels keep being retried; [R] rescans.")
        for address, name in new.items():
            await self._ask_role_for_new(address, name)

    async def _ask_role_for_new(self, address: str, name: str) -> None:
        known = self.known.get(address)
        default = known.role if known and known.role in ROLES else ("MFD" if self._role_taken("PFD") else "PFD")
        b = Bezel(address.upper(), name, default)
        client = self._new_client(b, address)
        try:
            async with self._radio_lock:
                await client.connect()
        except (BleakError, OSError, asyncio.TimeoutError) as e:
            log.warning("[BLE] Could not connect to %s %s: %s", name, address, e)
            return
        blink = asyncio.create_task(self._blink(client))
        try:
            ans = await self.console.ask(
                f"\n[BLE] Found {name} {address} (its backlight is flashing). "
                f"(P)FD, (M)FD or (K) skip? [Enter = {default}]", "PMK", default[0])
        finally:
            blink.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await blink
        if ans not in ("P", "M"):
            log.info("[BLE] Skipped %s", address)
            with contextlib.suppress(Exception):
                await client.disconnect()
            return
        b.role = "PFD" if ans == "P" else "MFD"
        b.client = client
        self.known.upsert(address, name=name, role=b.role, auto_reconnect=True)
        self._start(b)

    def _role_taken(self, role: str) -> bool:
        return any(b.role == role for b in self.bezels.values())

    def _add(self, address: str, name: str, role: str) -> None:
        self._start(Bezel(address.upper(), name, role))

    def _start(self, b: Bezel) -> None:
        self.bezels[b.address] = b
        b.task = asyncio.create_task(self._supervise(b), name=f"bezel-{b.address}")

    # ------------------------------------------------------------ connection
    async def _supervise(self, b: Bezel) -> None:
        """Keep one bezel connected for as long as the app runs."""
        delay = self.s.reconnect_min_sec
        failures = 0
        while True:
            try:
                if not (b.client and b.client.is_connected):
                    await self._connect(b)
                await self._subscribe(b)
                b.connected = True
                failures = 0
                delay = self.s.reconnect_min_sec
                self.known.mark_connected(b.address, b.name)
                log.info("[BLE] Connected %s", b.label)
                await self._write_backlight(b, self.backlight())
                await b.lost.wait()
                log.warning("[BLE] Lost %s. Reconnecting...", b.label)
            except asyncio.CancelledError:
                await self._drop(b)
                raise
            except (BleakError, OSError, asyncio.TimeoutError, LookupError) as e:
                failures += 1
                (log.info if failures == 1 else log.debug)("[BLE] %s not reachable yet (%s); will keep trying",
                                                           b.label, e or type(e).__name__)
            await self._drop(b)
            await asyncio.sleep(delay)
            delay = min(delay * 2, self.s.reconnect_max_sec)

    async def _find(self, address: str):
        """BLEDevice for address, from the last scan or a scan shared by all missing bezels."""
        if address not in self._seen:
            if self._scan_task is None or self._scan_task.done():
                missing = {a for a, x in self.bezels.items() if not x.connected}
                self._scan_task = asyncio.create_task(self.scan(expect=missing, min_sec=0, any_of=True))
            await asyncio.shield(self._scan_task)
        return self._seen.pop(address, None)

    async def _connect(self, b: Bezel) -> None:
        device = await self._find(b.address)
        if device is None:
            raise LookupError("not advertising")
        async with self._radio_lock:
            b.name = b.name or device.name or ""
            b.lost.clear()
            b.client = self._new_client(b, device)
            await b.client.connect()

    @staticmethod
    def _new_client(b: Bezel, target) -> BleakClient:
        loop = asyncio.get_running_loop()
        return BleakClient(target, disconnected_callback=lambda _c: loop.call_soon_threadsafe(b.lost.set),
                           timeout=20)

    async def _subscribe(self, b: Bezel) -> None:
        # On connect the bezel replays input made while it was disconnected, then
        # sends 0xCD. Discard that replay: stale presses must not reach the sim.
        loop = asyncio.get_running_loop()
        b.synced_at = loop.time() + SYNC_TIMEOUT_SEC
        synced = False

        def on_notify(_char, data: bytearray) -> None:
            nonlocal synced
            if not synced:
                if SYNC_BYTE in data:
                    stale = data[:data.rindex(SYNC_BYTE) + 1]
                    data = data[len(stale):]
                    synced = True
                elif loop.time() >= b.synced_at:
                    synced = True
                else:
                    stale, data = data, bytearray()
                if stale and len(stale) > 1:
                    log.info("[BLE] %s: ignored %d input(s) stored while disconnected", b.role, len(stale) - 1)
            if not data:
                return
            if self.echo_raw and len(data) > 1:
                log.info("[BLE] %s packet %s", b.role, data.hex(" "))
            self.on_packet(b.address, b.role, bytes(data))

        await b.client.start_notify(self.s.characteristic_uuid, on_notify)

    async def _drop(self, b: Bezel) -> None:
        was = b.connected
        b.connected = False
        if was:
            self.on_lost(b.address)
        if b.client is not None:
            with contextlib.suppress(Exception):
                await b.client.disconnect()
        b.client = None

    # ------------------------------------------------------------ backlight
    async def _write_backlight(self, b: Bezel | BleakClient, value: int) -> None:
        client = b.client if isinstance(b, Bezel) else b
        if isinstance(b, Bezel) and b.blinking:
            return
        if client is None or not client.is_connected:
            return
        try:
            await client.write_gatt_char(self.s.brightness_characteristic_uuid, bytes([value]), response=True)
        except (BleakError, OSError) as e:
            log.debug("backlight write failed: %s", e)

    async def apply_backlight(self) -> None:
        value = self.backlight()
        for b in list(self.bezels.values()):
            if b.connected:
                await self._write_backlight(b, value)

    async def _blink(self, client: BleakClient) -> None:
        """Flash a bezel's backlight until cancelled, then restore it."""
        try:
            while True:
                await self._write_backlight(client, level_to_byte(4))
                await asyncio.sleep(0.5)
                await self._write_backlight(client, level_to_byte(0))
                await asyncio.sleep(0.5)
        finally:
            await asyncio.shield(self._write_backlight(client, self.backlight()))

    # ------------------------------------------------------------ actions
    async def reassign_roles(self) -> None:
        """[L]: ask the role of every connected bezel, flashing each in turn."""
        connected = [b for b in self.bezels.values() if b.connected]
        if not connected:
            log.info("[BLE] No bezels connected.")
            return
        for b in connected:
            b.blinking = True
            blink = asyncio.create_task(self._blink(b.client))
            try:
                ans = await self.console.ask(
                    f"\n[BLE] {b.label} is flashing. (P)FD, (M)FD? [Enter = keep {b.role}]", "PM", b.role[0])
            finally:
                blink.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await blink
                b.blinking = False
            if ans in ("P", "M"):
                b.role = "PFD" if ans == "P" else "MFD"
                self.known.upsert(b.address, role=b.role)
        log.info("[BLE] Roles: %s", ", ".join(x.label for x in self.bezels.values()))

    async def reconnect_all(self) -> None:
        """[R]: drop and reconnect every bezel, then look for new ones."""
        for b in self.bezels.values():
            b.lost.set()
        await self.discover_new()

    async def stop(self) -> None:
        if self._scan_task:
            self._scan_task.cancel()
        for b in self.bezels.values():
            if b.task:
                b.task.cancel()
        await asyncio.gather(*(b.task for b in self.bezels.values() if b.task), return_exceptions=True)

    def status_lines(self) -> list[str]:
        if not self.bezels:
            return ["  (no bezels)"]
        return [f"  {b.label}: {'connected' if b.connected else 'searching'}" for b in self.bezels.values()]
