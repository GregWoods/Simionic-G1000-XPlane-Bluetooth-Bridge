"""X-Plane 12 local Web API client (REST + WebSocket on localhost:8086).

- Commands are sent over WebSocket with command_set_is_active (press/release or hold).
- Command and dataref IDs are looked up by name over REST and cached per connection
  (IDs only stay valid while that X-Plane session runs).
- The loaded aircraft is watched with a dataref subscription.
- Any failure drops the session; run() keeps reconnecting with backoff.

Docs: https://developer.x-plane.com/article/x-plane-web-api/
"""
from __future__ import annotations

import asyncio
import base64
import dataclasses
import itertools
import json
import logging
import time
import urllib.error
import urllib.request
from collections import deque
from dataclasses import dataclass
from typing import Callable
from urllib.parse import quote

import websockets
from websockets.asyncio.client import connect

from .command_map import Jump
from .config import XPlaneSettings

log = logging.getLogger("xpbridge.sim")

DR_ACF_PATH = "sim/aircraft/view/acf_relative_path"
DR_ACF_NAME = "sim/aircraft/view/acf_ui_name"
DR_FRAME_PERIOD = "sim/time/framerate_period"

# Ignore system proxy settings: X-Plane is always on localhost
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

MISSING_RETRY_SEC = 5.0   # how long a "no such command" answer is trusted
LOOKUP_CHUNK = 40         # names per REST lookup request


@dataclass
class _JumpState:
    """A knob in jump mode: its clicks are summed and written as one dataref value."""
    spec: Jump
    target: str | None = None    # dataref written (resolved via spec.select at start)
    passthrough: bool = False    # selector chose "-": leave clicks to the command path
    base: float | None = None    # dataref value read when the mode started
    acc: float = 0.0             # sum of click steps since then
    clicks: int = 0
    last_click: float = 0.0
    last_write: float = 0.0
    dirty: bool = False
    failed: bool = False


def decode_string_dataref(value) -> str:
    """Byte-array datarefs come as base64 strings (or, defensively, int lists)."""
    if isinstance(value, list):
        raw = bytes(int(x) & 0xFF for x in value)
    elif isinstance(value, str):
        try:
            raw = base64.b64decode(value, validate=True)
        except ValueError:
            raw = value.encode()
    else:
        return ""
    return raw.split(b"\0", 1)[0].decode("utf-8", "replace").strip()


class XPlaneClient:
    def __init__(self, settings: XPlaneSettings,
                 on_connection: Callable[[bool], None] = lambda c: None,
                 on_aircraft: Callable[[str, str], None] = lambda p, n: None):
        if settings.host.lower() == "localhost":
            # X-Plane listens on IPv4 only; Windows spends ~2 s per request failing
            # over from ::1 when given "localhost"
            settings = dataclasses.replace(settings, host="127.0.0.1")
        self.s = settings
        self.on_connection = on_connection
        self.on_aircraft = on_aircraft
        self.connected = False
        self.xplane_version = ""
        self.api_version = settings.api_version
        self.aircraft_path = ""
        self.aircraft_name = ""
        self._ws = None
        # Fires wait in one lane per command (paced per command, so a busy knob
        # never delays another); holds/releases go out immediately, in order
        self._lanes: dict[str, deque[float]] = {}
        self._holds: deque[tuple[str, bool]] = deque()
        self._kick = asyncio.Event()
        self._jump_specs: dict[str, Jump] = {}       # command -> its jump= spec
        self._jumps: dict[str, _JumpState] = {}      # dataref -> active jump mode
        self._dataref_ids: dict[str, int] = {}
        self.jumped = 0           # clicks delivered as dataref jumps
        self.frame_period = 0.0   # seconds, from X-Plane
        self.dropped = 0          # clicks dropped for lagging too far behind
        self._req_ids = itertools.count(1)
        self._pending: dict[int, str] = {}
        self._ids: dict[str, int] = {}
        self._missing: dict[str, float] = {}
        self._last_fire: dict[int, float] = {}
        self._dataref_names: dict[str, str] = {}   # id (as string) -> name
        self._aircraft_changed = False
        self._wake = asyncio.Event()

    # ------------------------------------------------------------ public API
    def fire(self, command: str, jump: Jump | None = None) -> None:
        """Press and release a command once. With jump, a fast-turn backlog is
        written to jump.dataref directly instead of being dropped."""
        if jump is not None:
            self._jump_specs[command] = jump
        self._enqueue(command, None)

    def hold(self, command: str, active: bool) -> None:
        """Begin (True) or end (False) a held command."""
        self._enqueue(command, active)

    def _enqueue(self, command: str, mode: bool | None) -> None:
        if not self.connected:
            # Never replay stale button presses after a reconnect
            log.debug("not connected; dropped %s", command)
            return
        if mode is None:
            self._lanes.setdefault(command, deque()).append(time.monotonic())
        else:
            self._holds.append((command, mode))
        self._kick.set()

    def request_reconnect(self) -> None:
        if self._ws is not None:
            asyncio.get_running_loop().create_task(self._ws.close())
        self._wake.set()

    async def resolve(self, names: set[str]) -> list[str]:
        """Look up command IDs ahead of use. Returns names X-Plane doesn't know."""
        if not self.connected:
            return []
        todo = [n for n in names if n not in self._ids]
        if todo:
            found = await self._lookup("commands", todo)
            self._ids.update(found)
            now = time.monotonic()
            for n in todo:
                if n not in found:
                    self._missing[n] = now
        return sorted(n for n in names if n not in self._ids)

    def forget_missing(self) -> None:
        """New aircraft may register new (plugin) commands: retry unknown names."""
        self._missing.clear()

    # ------------------------------------------------------------ connection
    async def run(self) -> None:
        delay = self.s.reconnect_min_sec
        waiting_logged = False
        while True:
            started = time.monotonic()
            try:
                await self._session()
            except asyncio.CancelledError:
                raise
            except (OSError, asyncio.TimeoutError, websockets.exceptions.WebSocketException,
                    urllib.error.URLError, ConnectionError) as e:
                if self.connected:
                    log.warning("[SIM] Lost connection to X-Plane (%s). Reconnecting...", e or type(e).__name__)
                elif not waiting_logged:
                    log.info("[SIM] Waiting for X-Plane at %s:%s ...", self.s.host, self.s.port)
                    waiting_logged = True
                else:
                    log.debug("connect failed: %r", e)
            except Exception:
                log.exception("[SIM] Unexpected error in X-Plane session; reconnecting")
            finally:
                if self.connected:
                    self._set_connected(False)
                    waiting_logged = True
                self._ws = None
            if time.monotonic() - started > 30:
                delay = self.s.reconnect_min_sec
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass
            delay = min(delay * 2, self.s.reconnect_max_sec)

    def _set_connected(self, value: bool) -> None:
        self.connected = value
        if not value:
            self.aircraft_path = self.aircraft_name = ""
            self._aircraft_changed = False
            self._lanes.clear()
            self._holds.clear()
            self._jumps.clear()
        try:
            self.on_connection(value)
        except Exception:
            log.exception("connection callback failed")

    async def _session(self) -> None:
        caps = await self._http_json(f"http://{self.s.host}:{self.s.port}/api/capabilities")
        versions = (caps or {}).get("api", {}).get("versions", [])
        self.xplane_version = (caps or {}).get("x-plane", {}).get("version", "?")
        api = self.s.api_version
        if versions and api not in versions:
            usable = [v for v in versions if v >= "v2"]
            if not usable:
                raise ConnectionError(f"X-Plane {self.xplane_version} has no Web API v2 (needs 12.1.4+)")
            api = max(usable)
            log.warning("[SIM] API %s not offered; using %s", self.s.api_version, api)
        self.api_version = api

        url = f"ws://{self.s.host}:{self.s.port}/api/{api}"
        async with connect(url, open_timeout=5, ping_interval=5, ping_timeout=10,
                           close_timeout=2, max_size=None, compression=None, proxy=None) as ws:
            self._ws = ws
            self._ids.clear()
            self._dataref_ids.clear()
            self._missing.clear()
            self._pending.clear()
            self._dataref_names.clear()
            self._set_connected(True)
            log.info("[SIM] Connected to X-Plane %s (Web API %s)", self.xplane_version, api)
            tasks = [asyncio.create_task(c) for c in (self._reader(ws), self._sender(ws), self._watch_aircraft(ws))]
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
                for t in done:
                    if t.exception():
                        raise t.exception()
            finally:
                for t in tasks:
                    t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    # ------------------------------------------------------------ websocket
    async def _send(self, ws, type_: str, params: dict, label: str) -> None:
        req_id = next(self._req_ids)
        if len(self._pending) > 500:
            self._pending.clear()
        self._pending[req_id] = label
        await ws.send(json.dumps({"req_id": req_id, "type": type_, "params": params}))

    async def _reader(self, ws) -> None:
        async for raw in ws:
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            kind = msg.get("type")
            if kind == "result":
                label = self._pending.pop(msg.get("req_id"), "request")
                if not msg.get("success", True):
                    log.warning("[SIM] X-Plane rejected %s: %s", label,
                                msg.get("error_message") or msg.get("error_code"))
            elif kind == "dataref_update_values":
                self._on_datarefs(msg.get("data", {}))
        raise ConnectionError("X-Plane closed the connection")

    def repeat_spacing(self) -> float:
        if self.frame_period > 0:
            return self.frame_period * self.s.frame_spacing_factor
        return self.s.fallback_spacing_ms / 1000.0

    async def _sender(self, ws) -> None:
        max_lag = self.s.max_lag_ms / 1000.0
        jump_after = self.s.jump_after_ms / 1000.0
        jump_rest = self.s.jump_rest_ms / 1000.0
        while True:
            self._kick.clear()
            while self._holds:
                command, active = self._holds.popleft()
                cid = await self._command_id(command)
                if cid is not None:
                    await self._send(ws, "command_set_is_active",
                                     {"commands": [{"id": cid, "is_active": active}]}, command)
            next_due = None
            for command, lane in list(self._lanes.items()):
                now = time.monotonic()
                spec = self._jump_specs.get(command)
                if spec and lane:
                    j = self._jumps.get(spec.dataref)
                    if j is None and now - lane[0] > jump_after:
                        # Backlog building up: switch this knob to direct writes
                        j = self._jumps[spec.dataref] = _JumpState(spec)
                        asyncio.create_task(self._read_jump_base(j))
                    if j is not None and j.passthrough:
                        j.last_click = lane[-1]        # keeps the mode (no re-read) while turning
                        j = None
                    if j is not None:
                        n = len(lane)
                        j.acc += n * self._jump_specs[command].step
                        j.clicks += n
                        j.last_click = lane[-1]
                        j.dirty = True
                        self._lanes.pop(command, None)
                        continue
                # Knob spun faster than X-Plane can follow: drop stale clicks at once
                while lane and now - lane[0] > max_lag:
                    lane.popleft()
                    self.dropped += 1
                    log.debug("dropped lagging %s", command)
                if not lane:
                    self._lanes.pop(command, None)
                    continue
                cid = await self._command_id(command)
                if cid is None:
                    self._lanes.pop(command, None)
                    continue
                # X-Plane registers a command once per frame: pace each command
                due = self._last_fire.get(cid, 0.0) + self.repeat_spacing()
                now = time.monotonic()
                if due <= now:
                    lane.popleft()
                    self._last_fire[cid] = now
                    await self._send(ws, "command_set_is_active",
                                     {"commands": [{"id": cid, "is_active": True, "duration": 0}]}, command)
                    due = now + self.repeat_spacing()
                    if not lane:
                        continue
                next_due = due if next_due is None else min(next_due, due)
            next_due = await self._service_jumps(ws, jump_rest, next_due)
            if self._holds:
                continue
            timeout = None if next_due is None else max(0.001, next_due - time.monotonic())
            try:
                await asyncio.wait_for(self._kick.wait(), timeout)
            except asyncio.TimeoutError:
                pass

    async def _service_jumps(self, ws, rest: float, next_due: float | None) -> float | None:
        """Write pending jump values (at most once per frame) and end idle jump modes."""
        def sooner(t):
            return t if next_due is None else min(next_due, t)
        for dref, j in list(self._jumps.items()):
            now = time.monotonic()
            if j.failed:
                self._jumps.pop(dref, None)
                continue
            if j.passthrough:
                if now - j.last_click > rest:
                    self._jumps.pop(dref, None)
                else:
                    next_due = sooner(j.last_click + rest)
                continue
            if j.base is None:
                continue                       # _read_jump_base kicks when ready
            if j.dirty:
                due = j.last_write + self.repeat_spacing()
                if now >= due:
                    value = j.base + j.acc
                    if j.spec.wrap:
                        value %= j.spec.wrap
                    await self._send(ws, "dataref_set_values",
                                     {"datarefs": [{"id": self._dataref_ids[j.target], "value": value}]},
                                     f"{j.target} = {value:g}")
                    j.dirty = False
                    j.last_write = time.monotonic()
                    next_due = sooner(j.last_write + rest)
                else:
                    next_due = sooner(due)
            elif now - j.last_click > rest:
                self._jumps.pop(dref, None)
                self.jumped += j.clicks
                log.info("[SIM] Fast turn: %d clicks written directly (%s %+g)", j.clicks, j.target, j.acc)
            else:
                next_due = sooner(j.last_click + rest)
        return next_due

    async def _read_jump_base(self, j: _JumpState) -> None:
        """Read the dataref once commands already sent for it have taken effect."""
        try:
            key = j.spec.dataref
            if j.spec.select:
                sel_id = await self._dataref_id(j.spec.select)
                if sel_id is None:
                    j.failed = True
                    return
                body = await self._http_json(
                    f"http://{self.s.host}:{self.s.port}/api/{self.api_version}/datarefs/{sel_id}/value")
                j.target = j.spec.target(float(body["data"]))
                if j.target is None:
                    # e.g. CRS with the CDI on GPS: no direct write, commands only
                    self.dropped += j.clicks
                    j.passthrough = True
                    return
            else:
                j.target = key
            dref = j.target
            if await self._dataref_id(dref) is None:
                j.failed = True
                return
            cids = [self._ids[c] for c, s in self._jump_specs.items() if s.dataref == key and c in self._ids]
            settle = max((self._last_fire.get(c, 0.0) for c in cids), default=0.0) \
                + 2 * max(self.frame_period, 0.02) - time.monotonic()
            if settle > 0:
                await asyncio.sleep(settle)
            body = await self._http_json(
                f"http://{self.s.host}:{self.s.port}/api/{self.api_version}/datarefs/{self._dataref_ids[dref]}/value")
            j.base = float(body["data"])
        except Exception as e:
            log.warning("[SIM] Could not read %s for a fast turn (%s)", j.target or j.spec.dataref, e)
            j.failed = True
        finally:
            self._kick.set()

    async def _dataref_id(self, dref: str) -> int | None:
        if dref not in self._dataref_ids:
            found = await self._lookup("datarefs", [dref])
            if dref not in found:
                log.warning("[SIM] jump dataref '%s' not found; fast clicks are lost", dref)
                return None
            self._dataref_ids[dref] = found[dref]
        return self._dataref_ids[dref]

    async def _command_id(self, name: str) -> int | None:
        if name in self._ids:
            return self._ids[name]
        if time.monotonic() - self._missing.get(name, -1e9) < MISSING_RETRY_SEC:
            return None
        found = await self._lookup("commands", [name])
        if name in found:
            self._ids[name] = found[name]
            return found[name]
        if name not in self._missing:
            log.warning("[SIM] X-Plane has no command '%s' (check the map file)", name)
        self._missing[name] = time.monotonic()
        return None

    # ------------------------------------------------------------ aircraft
    async def _watch_aircraft(self, ws) -> None:
        # Dataref lists are empty until a flight is loaded, so poll until found
        while True:
            found = await self._lookup("datarefs", [DR_ACF_PATH, DR_ACF_NAME, DR_FRAME_PERIOD])
            if DR_ACF_PATH in found:
                break
            await asyncio.sleep(2)
        self._dataref_names = {str(i): n for n, i in found.items()}
        await self._send(ws, "dataref_subscribe_values",
                         {"datarefs": [{"id": i} for i in found.values()]}, "aircraft subscription")
        await asyncio.Future()  # keep running until cancelled

    def _on_datarefs(self, data: dict) -> None:
        for key, value in data.items():
            name = self._dataref_names.get(str(key))
            if name == DR_ACF_PATH:
                path = decode_string_dataref(value)
                if path != self.aircraft_path:
                    self.aircraft_path = path
                    self._aircraft_changed = True
            elif name == DR_ACF_NAME:
                self.aircraft_name = decode_string_dataref(value)
            elif name == DR_FRAME_PERIOD and isinstance(value, (int, float)) and 0 < value < 1:
                self.frame_period = float(value)
        if self._aircraft_changed and self.aircraft_path:
            self._aircraft_changed = False
            name = self.aircraft_name or self.aircraft_path.rsplit("/", 1)[-1]
            try:
                self.on_aircraft(self.aircraft_path, name)
            except Exception:
                log.exception("aircraft callback failed")

    # ------------------------------------------------------------ REST
    async def _lookup(self, kind: str, names: list[str]) -> dict[str, int]:
        """Map names to IDs via GET /api/vN/{commands|datarefs}?filter[name]=..."""
        result: dict[str, int] = {}
        base = f"http://{self.s.host}:{self.s.port}/api/{self.api_version}/{kind}"
        for i in range(0, len(names), LOOKUP_CHUNK):
            chunk = names[i:i + LOOKUP_CHUNK]
            query = "&".join(f"filter[name]={quote(n, safe='/')}" for n in chunk)
            body = await self._http_json(f"{base}?{query}")
            if body is None and len(chunk) > 1:
                # A 404 may mean just one name is unknown: look them up one by one
                for n in chunk:
                    result.update(await self._lookup(kind, [n]))
                continue
            for item in (body or {}).get("data", []):
                if "name" in item and "id" in item:
                    result[item["name"]] = int(item["id"])
        return result

    @staticmethod
    async def _http_json(url: str):
        def get():
            req = urllib.request.Request(url, headers={"Accept": "application/json"})
            try:
                with _OPENER.open(req, timeout=3) as r:
                    return json.loads(r.read() or b"null")
            except urllib.error.HTTPError as e:
                if e.code == 404:      # unknown name / endpoint
                    return None
                if e.code == 403:
                    raise ConnectionError("X-Plane refused the request: turn off "
                                          "Settings > Network > 'Disable incoming traffic'") from None
                raise
        return await asyncio.to_thread(get)
