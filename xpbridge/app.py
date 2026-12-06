"""Wires bezels -> dispatcher -> X-Plane, plus per-aircraft maps and console hotkeys."""
from __future__ import annotations

import asyncio
import contextlib
import difflib
import logging

from .bezels import BezelManager, level_to_byte
from .command_map import CommandMap, MapError, load_map
from .config import AircraftMaps, KnownDevices, Settings
from .console import CTRL_C, ESC, Console
from .dispatcher import Dispatcher
from .xplane import XPlaneClient

log = logging.getLogger("xpbridge")

HELP = """
  Console keys
  [H] Help                         [?] Status (X-Plane, aircraft, map, bezels)
  [1]-[4] Backlight brightness     [0] Backlight off
  [C] Toggle command echo          [A] Assign a map to the current aircraft
  [M] Reload map files             [L] Set bezel roles (PFD/MFD)
  [R] Reconnect bezels + X-Plane   [Q] Quit
"""


class App:
    def __init__(self, settings: Settings):
        self.s = settings
        self.known = KnownDevices(settings.resolve(settings.general.known_devices_file))
        self.aircraft_maps = AircraftMaps(settings.resolve(settings.general.aircraft_maps_file))
        self.maps: dict[str, CommandMap] = {}
        self.active_map_id = ""
        self.brightness = settings.bezel.default_brightness
        self.console = Console()
        self.xp = XPlaneClient(settings.xplane, on_connection=self._on_sim_connection,
                               on_aircraft=self._on_aircraft)
        self.dispatcher = Dispatcher(settings.bezel, self.xp, echo=lambda m: log.info("[CMD] %s", m))
        self.dispatcher.echo_enabled = settings.general.print_commands
        self.bezels = BezelManager(settings.bezel, self.known, self.console,
                                   on_packet=self.dispatcher.on_packet,
                                   on_lost=self.dispatcher.device_lost,
                                   backlight=self.backlight_byte)
        self.bezels.echo_raw = self.dispatcher.echo_enabled
        self._tasks: set[asyncio.Task] = set()

    # ------------------------------------------------------------ helpers
    def _spawn(self, coro) -> None:
        t = asyncio.create_task(coro)
        self._tasks.add(t)
        t.add_done_callback(self._task_done)

    def _task_done(self, t: asyncio.Task) -> None:
        self._tasks.discard(t)
        if not t.cancelled() and t.exception():
            log.error("background task failed", exc_info=t.exception())

    def backlight_byte(self) -> int:
        if self.s.bezel.backlight_off_without_sim and not self.xp.connected:
            return level_to_byte(0)
        return level_to_byte(self.brightness)

    # ------------------------------------------------------------ maps
    def load_maps(self) -> None:
        maps = {}
        for m in self.s.maps.values():
            try:
                cmap, warnings = load_map(m.file, m.name)
            except MapError as e:
                log.error("[MAP] %s", e)
                continue
            for w in warnings:
                log.warning("[MAP] %s", w)
            maps[m.id] = cmap
            log.info("[MAP] Loaded '%s' (%d inputs)", m.name, len(cmap.short) + len(cmap.long))
        self.maps = maps
        if not maps:
            log.error("[MAP] No map could be loaded; bezel input does nothing until one is fixed ([M] reloads).")

    def activate_map(self, map_id: str) -> None:
        cmap = self.maps.get(map_id)
        if cmap is None:
            log.error("[MAP] Map '%s' isn't loaded; keeping the current one", map_id)
            return
        self.active_map_id = map_id
        self.dispatcher.command_map = cmap
        log.info("[MAP] Active map: %s", cmap.name)
        if self.xp.connected:
            self._spawn(self._validate_map(cmap))

    async def _validate_map(self, cmap: CommandMap) -> None:
        missing = await self.xp.resolve(cmap.command_names())
        if missing:
            log.warning("[MAP] %d command(s) in '%s' are unknown to this aircraft/X-Plane:\n    %s",
                        len(missing), cmap.name, "\n    ".join(missing))
        else:
            log.info("[MAP] All %d commands in '%s' exist in X-Plane.", len(cmap.command_names()), cmap.name)

    def choose_map(self, acf_path: str) -> tuple[str, str]:
        """Pick a map for an aircraft: (map_id, reason)."""
        remembered = self.aircraft_maps.get(acf_path)
        if remembered in self.maps:
            return remembered, "remembered"
        low = acf_path.lower()
        for m in self.s.maps.values():
            if m.id in self.maps and any(p.lower() in low for p in m.aircraft):
                return m.id, "matched settings.toml"
        known = [p for p, e in self.aircraft_maps.entries.items() if e.get("map_id") in self.maps]
        close = difflib.get_close_matches(acf_path, known, n=1, cutoff=0.6)
        if close:
            return self.aircraft_maps.get(close[0]), f"similar to {close[0].rsplit('/', 1)[-1]}"
        return self.s.general.default_map, "default"

    # ------------------------------------------------------------ X-Plane events
    def _on_sim_connection(self, connected: bool) -> None:
        if connected:
            self.xp.forget_missing()
        else:
            self.dispatcher.reset_all()
        self._spawn(self.bezels.apply_backlight())

    def _on_aircraft(self, acf_path: str, name: str) -> None:
        self.xp.forget_missing()
        map_id, reason = self.choose_map(acf_path)
        log.info("[SIM] Aircraft: %s  (%s)", name, acf_path)
        if reason == "remembered":
            self.aircraft_maps.touch(acf_path)
        else:
            self.aircraft_maps.set(acf_path, name, map_id)
            log.info("[MAP] New aircraft: using '%s' (%s). Press [A] to choose another.",
                     self.s.maps[map_id].name, reason)
        self.activate_map(map_id)

    # ------------------------------------------------------------ hotkeys
    async def hotkeys(self) -> None:
        print(HELP)
        while True:
            key = (await self.console.next_key()).upper()
            if key in ("Q", CTRL_C):
                log.info("Quitting...")
                return
            elif key == "H":
                print(HELP)
            elif key in "01234" and len(key) == 1:
                self.brightness = int(key)
                log.info("[BLE] Backlight %s", "off" if key == "0" else f"level {key}")
                if not self.xp.connected and self.s.bezel.backlight_off_without_sim:
                    log.info("[BLE] (stays off until X-Plane is connected)")
                await self.bezels.apply_backlight()
            elif key == "C":
                self.dispatcher.echo_enabled = not self.dispatcher.echo_enabled
                self.bezels.echo_raw = self.dispatcher.echo_enabled
                log.info("[CMD] Command echo %s", "ON" if self.dispatcher.echo_enabled else "OFF")
            elif key == "A":
                await self.assign_map()
            elif key == "M":
                self.load_maps()
                if self.xp.aircraft_path:
                    self._on_aircraft(self.xp.aircraft_path, self.xp.aircraft_name)
                else:
                    self.activate_map(self.active_map_id or self.s.general.default_map)
            elif key == "L":
                await self.bezels.reassign_roles()
            elif key == "R":
                log.info("Reconnecting bezels and X-Plane...")
                self.xp.request_reconnect()
                await self.bezels.reconnect_all()
            elif key == "?":
                self.print_status()

    async def assign_map(self) -> None:
        if not self.xp.aircraft_path:
            log.info("[MAP] No aircraft detected yet (is a flight loaded?).")
            return
        ids = list(self.maps)[:9]
        print(f"\n  Map for {self.xp.aircraft_name}:")
        for i, map_id in enumerate(ids, 1):
            mark = "*" if map_id == self.active_map_id else " "
            print(f"   {mark}[{i}] {self.maps[map_id].name}")
        ans = await self.console.ask("  Choose a number (Esc cancels):", "".join(str(i) for i in range(1, len(ids) + 1)))
        if ans is None:
            return
        map_id = ids[int(ans) - 1]
        self.aircraft_maps.set(self.xp.aircraft_path, self.xp.aircraft_name, map_id)
        self.activate_map(map_id)

    def print_status(self) -> None:
        xp = (f"connected, X-Plane {self.xp.xplane_version} (API {self.xp.api_version})"
              if self.xp.connected else "not connected")
        lines = [
            "",
            f"  X-Plane : {xp}",
            f"  Aircraft: {self.xp.aircraft_name or '-'}  {self.xp.aircraft_path}",
            f"  Map     : {self.maps[self.active_map_id].name if self.active_map_id in self.maps else '-'}",
            f"  Backlight {self.brightness}, command echo {'on' if self.dispatcher.echo_enabled else 'off'}",
            "  Bezels  :",
            *self.bezels.status_lines(),
            "",
        ]
        print("\n".join(lines))

    # ------------------------------------------------------------ main
    async def run(self) -> None:
        self.console.start()
        self.load_maps()
        if self.s.general.default_map in self.maps:
            self.activate_map(self.s.general.default_map)
        sim = asyncio.create_task(self.xp.run(), name="xplane")
        ble = asyncio.create_task(self.bezels.start(), name="ble-start")
        try:
            await self.hotkeys()
        finally:
            for t in (sim, ble, *self._tasks):
                t.cancel()
            await self.bezels.stop()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.gather(sim, ble, return_exceptions=True)
