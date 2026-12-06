"""Turns bezel bytes into X-Plane command actions.

Pure logic (no I/O) so it can be unit tested: the clock, timer scheduling and the
command sink are injected.

Bezel protocol: each notification carries one or more input codes. A button
sends B on press and B+1 on release. A knob sends one code per detent (click),
a different code per direction; when turned fast, the bezel batches several
clicks into one notification (e.g. 27 27 27 27).
"""
from __future__ import annotations

import asyncio
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Callable, Protocol

from .command_map import Action, CommandMap
from .config import BezelSettings


class CommandSink(Protocol):
    def fire(self, command: str, jump=None) -> None: ...  # press and release once
    def hold(self, command: str, active: bool) -> None: ...  # begin / end


class TimerHandle(Protocol):
    def cancel(self) -> None: ...


def _asyncio_call_later(delay: float, fn: Callable[[], None]) -> TimerHandle:
    return asyncio.get_running_loop().call_later(delay, fn)


@dataclass
class _PendingLong:
    role: str
    byte: int
    short: Action | None
    long: Action
    handle: TimerHandle
    token: object


@dataclass
class _DeviceState:
    pending: _PendingLong | None = None
    holds: dict[int, list[str]] = field(default_factory=dict)   # press byte -> held commands
    history: dict[int, deque] = field(default_factory=dict)     # byte -> recent [time, clicks, multiplier]


class Dispatcher:
    def __init__(self, settings: BezelSettings, sink: CommandSink,
                 echo: Callable[[str], None] | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 call_later: Callable[[float, Callable[[], None]], TimerHandle] = _asyncio_call_later):
        self.settings = settings
        self.sink = sink
        self.echo_fn = echo
        self.echo_enabled = False
        self.clock = clock
        self.call_later = call_later
        self.command_map: CommandMap | None = None
        self._devices: dict[str, _DeviceState] = {}

    def _echo(self, msg: str) -> None:
        if self.echo_enabled and self.echo_fn:
            self.echo_fn(msg)

    # ---------------------------------------------------------------- input
    def on_packet(self, device: str, role: str, data: bytes) -> None:
        """Handle one BLE notification: every byte counts; repeats are batched clicks."""
        i = 0
        while i < len(data):
            j = i
            while j < len(data) and data[j] == data[i]:
                j += 1
            self.on_input(device, role, data[i], clicks=j - i)
            i = j

    def on_input(self, device: str, role: str, byte: int, clicks: int = 1) -> None:
        st = self._devices.setdefault(device, _DeviceState())
        now = self.clock()
        release_of = (byte - 1) & 0xFF

        # A pending long press is resolved as a short press by its release byte
        p = st.pending
        if p and byte == ((p.byte + 1) & 0xFF):
            p.handle.cancel()
            st.pending = None
            if p.short:
                self._echo(f"{p.role} 0x{p.byte:02X} short press -> {p.short}")
                self._run(st, p.short, 1, p.byte, allow_hold=False)

        # End any commands held by the matching press byte
        for cmd in st.holds.pop(release_of, []):
            self.sink.hold(cmd, False)

        if self._is_bounce(st, role, byte, clicks, now):
            self._echo(f"{role} 0x{byte:02X} x{clicks} ignored (bounce during fast turn)")
            return

        # B ends the fast-turn history of B-1: a button's release stops two quick
        # presses counting as a fast knob turn
        st.history.pop(release_of, None)

        cmap = self.command_map
        short, long = cmap.lookup(role, byte) if cmap else (None, None)
        if not short and not long:
            if not (p and byte == ((p.byte + 1) & 0xFF)):
                self._echo(f"{role} 0x{byte:02X} (unmapped)")
            return

        if long:
            if st.pending:  # another button still down: drop its long-press timer
                st.pending.handle.cancel()
            token = object()
            handle = self.call_later(self.settings.long_press_ms / 1000.0,
                                     lambda: self._long_fired(device, token))
            st.pending = _PendingLong(role, byte, short, long, handle, token)
            return

        reps, catch_up = self._repetitions(st, byte, now, clicks) if short.fast else (1, 0)
        count = reps * clicks + catch_up
        self._echo(f"{role} 0x{byte:02X} -> {short}"
                   + (f"  (x{count}: {clicks} click{'s' if clicks > 1 else ''}"
                      + (f", fast x{reps}" if reps > 1 else "")
                      + (f", +{catch_up} catch-up" if catch_up else "") + ")" if count > 1 else ""))
        self._run(st, short, count, byte, allow_hold=clicks == 1)

    def _is_bounce(self, st: _DeviceState, role: str, byte: int, clicks: int, now: float) -> bool:
        """A few clicks against a knob that is currently turning fast the other way.

        Knob directions come in pairs (e.g. HDG 0x44 / 0x45), so the other
        direction is byte ^ 1. Only fast-flagged lines keep a history, and a
        multiplier > 1 means that turn is fast right now.
        """
        if clicks > self.settings.bounce_max_clicks:
            return False
        h = st.history.get(byte ^ 1)
        if not h or h[-1][2] <= 1 or (now - h[-1][0]) * 1000 > self.settings.bounce_window_ms:
            return False
        short = self.command_map.lookup(role, byte)[0] if self.command_map else None
        return bool(short and short.fast)

    def _long_fired(self, device: str, token: object) -> None:
        st = self._devices.get(device)
        p = st.pending if st else None
        if not p or p.token is not token:
            return
        st.pending = None
        self._echo(f"{p.role} 0x{p.byte:02X} long press -> {p.long}")
        self._run(st, p.long, 1, p.byte, allow_hold=False)

    def _run(self, st: _DeviceState, action: Action, reps: int, byte: int, allow_hold: bool) -> None:
        for step in action.steps:
            if step.hold and allow_hold:
                self.sink.hold(step.command, True)
                st.holds.setdefault(byte, []).append(step.command)
            else:
                for _ in range(step.repeat * reps):
                    if action.jump:
                        self.sink.fire(step.command, jump=action.jump)
                    else:
                        self.sink.fire(step.command)

    def _repetitions(self, st: _DeviceState, byte: int, now: float, clicks: int = 1) -> tuple[int, int]:
        """Fast-turn multiplier from the average time per click over recent packets.

        Returns (multiplier, catch_up). The first packet of a turn can't be judged
        (no timing yet), so it counts x1; when later packets show the turn is fast,
        catch_up adds the steps the earlier packets in the window missed, so a fast
        turn doesn't feel like it ramps up.
        """
        s = self.settings
        hist = st.history.setdefault(byte, deque(maxlen=5))
        if hist and (now - hist[-1][0]) * 1000 > s.new_turn_pause_ms:
            hist.clear()
        entry = [now, clicks, 1]
        hist.append(entry)
        # Speed comes from packet timing only: clicks are bunched unevenly into
        # packets, so even slow turns produce packets of 3-5 clicks
        if len(hist) < 2:
            return 1, 0
        later_clicks = sum(n for _, n, _ in list(hist)[1:])
        avg_ms = (hist[-1][0] - hist[0][0]) * 1000 / later_clicks
        if 0 < avg_ms <= s.fast_turn_ms_2:
            reps = s.fast_turn_steps_2
        elif 0 < avg_ms <= s.fast_turn_ms_1:
            reps = s.fast_turn_steps_1
        else:
            reps = 1
        entry[2] = reps
        catch_up = 0
        for e in hist:
            if e is not entry and e[2] < reps:
                catch_up += (reps - e[2]) * e[1]
                e[2] = reps
        return reps, catch_up

    # ------------------------------------------------------------ lifecycle
    def device_lost(self, device: str) -> None:
        """Bezel disconnected: release its held commands and forget its state."""
        st = self._devices.pop(device, None)
        if not st:
            return
        if st.pending:
            st.pending.handle.cancel()
        for cmds in st.holds.values():
            for cmd in cmds:
                self.sink.hold(cmd, False)

    def reset_all(self) -> None:
        for dev in list(self._devices):
            self.device_lost(dev)
