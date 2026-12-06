"""Runs XPlaneClient against a fake X-Plane Web API (REST + WebSocket on one port)."""
import asyncio
import base64
import json
import socket
from http import HTTPStatus
from urllib.parse import parse_qs, urlparse

import pytest
from websockets.asyncio.server import serve
from websockets.datastructures import Headers
from websockets.http11 import Response

from xpbridge.config import XPlaneSettings
from xpbridge.xplane import DR_ACF_NAME, DR_ACF_PATH, XPlaneClient, decode_string_dataref

COMMANDS = {"sim/GPS/g1000n1_ent": 11, "sim/GPS/g1000n1_pan_right": 12}
HDG_DR = "sim/cockpit2/autopilot/heading_dial_deg_mag_pilot"
NAV1_OBS = "sim/cockpit2/radios/actuators/nav1_obs_deg_mag_pilot"
NAV2_OBS = "sim/cockpit2/radios/actuators/nav2_obs_deg_mag_pilot"
CDI_SRC = "sim/cockpit2/radios/actuators/HSI_source_select_pilot"
DATAREFS = {DR_ACF_PATH: 501, DR_ACF_NAME: 502, HDG_DR: 503, NAV1_OBS: 504, NAV2_OBS: 505, CDI_SRC: 506}


def b64(s):
    return base64.b64encode(s.encode() + b"\0\0").decode()


class FakeXPlane:
    def __init__(self, port):
        self.port = port
        self.received = []
        self.server = None
        self.clients = set()
        self.values = {503: 350.0, 504: 10.0, 505: 20.0, 506: 0}

    def _http(self, connection, request):
        url = urlparse(request.path)
        if "upgrade" in request.headers.get("Connection", "").lower():
            return None   # WebSocket handshake
        if url.path == "/api/capabilities":
            body = {"api": {"versions": ["v1", "v2", "v3"]}, "x-plane": {"version": "12.4.4"}}
        elif url.path.startswith("/api/v2/datarefs/") and url.path.endswith("/value"):
            body = {"data": self.values[int(url.path.split("/")[4])]}
        elif url.path in ("/api/v2/commands", "/api/v2/datarefs"):
            table = COMMANDS if url.path.endswith("commands") else DATAREFS
            names = parse_qs(url.query).get("filter[name]", [])
            if any(n not in table for n in names):
                return Response(404, "Not Found", Headers({"Content-Type": "application/json"}),
                                b'{"error_code":"invalid_command_name"}')
            body = {"data": [{"id": table[n], "name": n} for n in names]}
        else:
            return Response(404, "Not Found", Headers(), b"")
        data = json.dumps(body).encode()
        return Response(200, "OK", Headers({"Content-Type": "application/json",
                                            "Content-Length": str(len(data))}), data)

    async def _ws(self, ws):
        self.clients.add(ws)
        try:
            async for raw in ws:
                msg = json.loads(raw)
                self.received.append(msg)
                await ws.send(json.dumps({"req_id": msg["req_id"], "type": "result", "success": True}))
                if msg["type"] == "dataref_set_values":
                    for d in msg["params"]["datarefs"]:
                        self.values[d["id"]] = d["value"]
                if msg["type"] == "dataref_subscribe_values":
                    await ws.send(json.dumps({"type": "dataref_update_values", "data": {
                        "501": b64("Aircraft/Laminar Research/Cessna 172 SP/Cessna_172SP_G1000.acf"),
                        "502": b64("Cessna 172 SP G1000")}}))
        finally:
            self.clients.discard(ws)

    async def start(self):
        self.server = await serve(self._ws, "127.0.0.1", self.port, process_request=self._http)

    async def stop(self):
        self.server.close()
        for ws in list(self.clients):
            await ws.close()
        await self.server.wait_closed()


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def wait_for(cond, timeout=5.0):
    for _ in range(int(timeout / 0.02)):
        if cond():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("timed out")


def test_decode_string_dataref():
    assert decode_string_dataref(b64("abc")) == "abc"
    assert decode_string_dataref([104, 105, 0, 0]) == "hi"
    assert decode_string_dataref(None) == ""


def test_connect_command_aircraft_and_reconnect():
    async def scenario():
        port = free_port()
        fake = FakeXPlane(port)
        await fake.start()
        events, aircraft = [], []
        xp = XPlaneClient(XPlaneSettings(port=port, reconnect_min_sec=0.1, reconnect_max_sec=0.2,
                                         fallback_spacing_ms=1),
                          on_connection=events.append, on_aircraft=lambda p, n: aircraft.append((p, n)))
        task = asyncio.create_task(xp.run())
        try:
            await wait_for(lambda: xp.connected)
            await wait_for(lambda: aircraft)
            assert aircraft[0] == ("Aircraft/Laminar Research/Cessna 172 SP/Cessna_172SP_G1000.acf",
                                   "Cessna 172 SP G1000")

            missing = await xp.resolve({"sim/GPS/g1000n1_ent", "sim/does/not_exist"})
            assert missing == ["sim/does/not_exist"]

            xp.fire("sim/GPS/g1000n1_ent")
            xp.fire("sim/GPS/g1000n1_ent")
            xp.hold("sim/GPS/g1000n1_pan_right", True)
            xp.hold("sim/GPS/g1000n1_pan_right", False)
            xp.fire("sim/does/not_exist")      # logged and skipped, doesn't break the session
            cmds = lambda: [m["params"]["commands"][0] for m in fake.received if m["type"] == "command_set_is_active"]
            await wait_for(lambda: len(cmds()) == 4)
            # per command, order is kept; holds don't wait behind paced clicks
            assert [c for c in cmds() if c["id"] == 11] == [{"id": 11, "is_active": True, "duration": 0}] * 2
            assert [c for c in cmds() if c["id"] == 12] == [{"id": 12, "is_active": True},
                                                             {"id": 12, "is_active": False}]

            # X-Plane goes away -> disconnected; comes back -> reconnects by itself
            await fake.stop()
            await wait_for(lambda: not xp.connected)
            xp.fire("sim/GPS/g1000n1_ent")       # dropped while disconnected
            fake.received.clear()
            fake = FakeXPlane(port)
            await fake.start()
            await wait_for(lambda: xp.connected)
            await wait_for(lambda: len(aircraft) == 2)   # aircraft re-reported after reconnect
            assert events == [True, False, True]
            assert not [m for m in fake.received if m["type"] == "command_set_is_active"]
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await fake.stop()

    asyncio.run(asyncio.wait_for(scenario(), 30))


def test_lagging_clicks_are_dropped_not_replayed():
    async def scenario():
        port = free_port()
        fake = FakeXPlane(port)
        await fake.start()
        # 100 ms between repeats, 250 ms max lag: of 10 rapid clicks only ~3 can go out in time
        xp = XPlaneClient(XPlaneSettings(port=port, fallback_spacing_ms=100, max_lag_ms=250))
        task = asyncio.create_task(xp.run())
        try:
            await wait_for(lambda: xp.connected)
            await xp.resolve({"sim/GPS/g1000n1_ent"})
            for _ in range(10):
                xp.fire("sim/GPS/g1000n1_ent")
            await asyncio.sleep(1.5)
            sent = [m for m in fake.received if m["type"] == "command_set_is_active"]
            assert 2 <= len(sent) <= 4
            assert xp.dropped == 10 - len(sent)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await fake.stop()

    asyncio.run(asyncio.wait_for(scenario(), 20))


def test_busy_knob_does_not_delay_other_commands():
    async def scenario():
        port = free_port()
        fake = FakeXPlane(port)
        await fake.start()
        xp = XPlaneClient(XPlaneSettings(port=port, fallback_spacing_ms=100, max_lag_ms=250))
        task = asyncio.create_task(xp.run())
        try:
            await wait_for(lambda: xp.connected)
            await xp.resolve(set(COMMANDS))
            for _ in range(20):                       # flood one command
                xp.fire("sim/GPS/g1000n1_ent")
            xp.fire("sim/GPS/g1000n1_pan_right")      # another knob, one click
            sent = lambda: [m["params"]["commands"][0]["id"] for m in fake.received
                            if m["type"] == "command_set_is_active"]
            await wait_for(lambda: 12 in sent(), timeout=0.2)   # goes out at once
            await asyncio.sleep(1.0)
            assert sent().count(11) <= 4                         # flood paced + capped
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await fake.stop()

    asyncio.run(asyncio.wait_for(scenario(), 20))


def test_fast_turn_jumps_dataref_instead_of_dropping():
    from xpbridge.command_map import Jump

    async def scenario():
        port = free_port()
        fake = FakeXPlane(port)
        await fake.start()
        up = Jump(HDG_DR, 1, 360)
        xp = XPlaneClient(XPlaneSettings(port=port, fallback_spacing_ms=40, max_lag_ms=400,
                                         jump_after_ms=100, jump_rest_ms=200))
        task = asyncio.create_task(xp.run())
        try:
            await wait_for(lambda: xp.connected)
            await xp.resolve({"sim/GPS/g1000n1_ent"})
            # 30 clicks in one burst, far faster than one per 40 ms "frame"
            for _ in range(30):
                xp.fire("sim/GPS/g1000n1_ent", jump=up)
            await wait_for(lambda: not xp._jumps and xp.jumped > 0, timeout=5)
            cmds = sum(m["type"] == "command_set_is_active" for m in fake.received)
            assert xp.dropped == 0
            assert cmds + xp.jumped == 30
            # bug started at 350; commands don't move it in the fake, so only the jump does
            assert fake.values[503] == (350 + xp.jumped) % 360
            # slow clicks afterwards go out as normal commands again
            fake.received.clear()
            xp.fire("sim/GPS/g1000n1_ent", jump=up)
            await asyncio.sleep(0.3)
            assert [m["type"] for m in fake.received] == ["command_set_is_active"]
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await fake.stop()

    asyncio.run(asyncio.wait_for(scenario(), 20))


def test_jump_by_selector_picks_dataref_or_falls_back_to_commands():
    from xpbridge.command_map import Jump

    async def scenario():
        port = free_port()
        fake = FakeXPlane(port)
        await fake.start()
        crs = Jump(f"{NAV1_OBS}|{NAV2_OBS}|-", 1, 360, CDI_SRC)
        xp = XPlaneClient(XPlaneSettings(port=port, fallback_spacing_ms=40, max_lag_ms=400,
                                         jump_after_ms=100, jump_rest_ms=200))
        task = asyncio.create_task(xp.run())
        try:
            await wait_for(lambda: xp.connected)
            await xp.resolve({"sim/GPS/g1000n1_ent"})
            # CDI on NAV2 (1): the fast turn goes to NAV2 OBS only
            fake.values[506] = 1
            for _ in range(30):
                xp.fire("sim/GPS/g1000n1_ent", jump=crs)
            await wait_for(lambda: not xp._jumps and xp.jumped > 0, timeout=5)
            assert fake.values[505] == 20 + xp.jumped and fake.values[504] == 10.0
            # CDI on GPS (2): no direct writes, commands with the usual lag drops
            fake.values[506] = 2
            fake.received.clear()
            jumped = xp.jumped
            for _ in range(30):
                xp.fire("sim/GPS/g1000n1_ent", jump=crs)
            await wait_for(lambda: not xp._jumps and not xp._lanes, timeout=5)
            assert not any(m["type"] == "dataref_set_values" for m in fake.received)
            cmds = sum(m["type"] == "command_set_is_active" for m in fake.received)
            assert xp.jumped == jumped and cmds + xp.dropped == 30 and cmds > 1
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await fake.stop()

    asyncio.run(asyncio.wait_for(scenario(), 20))
