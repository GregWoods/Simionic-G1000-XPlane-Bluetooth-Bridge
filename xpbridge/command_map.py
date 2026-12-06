"""Parser for .map files: which X-Plane command(s) each bezel byte triggers."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

KEY_RE = re.compile(r"^(?P<role>[A-Za-z]+)_(?P<code>[0-9A-Fa-f]{2})(?P<long>_[Ll])?$")
STEP_RE = re.compile(r"^(?P<hold>\+)?(?P<cmd>[A-Za-z0-9_./-]+)(?:\*(?P<rep>\d+))?$")


@dataclass(frozen=True)
class Step:
    command: str
    hold: bool = False
    repeat: int = 1

    def __str__(self) -> str:
        return f"{'+' if self.hold else ''}{self.command}{'*' + str(self.repeat) if self.repeat > 1 else ''}"


@dataclass(frozen=True)
class Jump:
    """jump=dataref:step[:wrap] - when a knob outruns X-Plane, write the dataref directly.

    With jump_by=selector, dataref is a list of choices "a|b|-": the selector
    dataref's value (0, 1, ...) picks one when a fast turn starts; "-" means no
    direct write (commands only, as for a knob without jump=).
    """
    dataref: str
    step: float
    wrap: float | None = None
    select: str | None = None

    @property
    def choices(self) -> list[str]:
        return self.dataref.split("|")

    def target(self, selector_value: float | None = None) -> str | None:
        if not self.select:
            return self.dataref
        i = int(round(selector_value)) if selector_value is not None else -1
        choice = self.choices[i] if 0 <= i < len(self.choices) else "-"
        return None if choice == "-" else choice

    def __str__(self) -> str:
        return (f"jump={self.dataref}:{self.step:+g}" + (f":{self.wrap:g}" if self.wrap else "")
                + (f"  jump_by={self.select}" if self.select else ""))


@dataclass(frozen=True)
class Action:
    steps: tuple[Step, ...]
    fast: bool = False          # knob acceleration opted in ("fast" flag)
    jump: Jump | None = None    # fast-turn overflow written as a dataref

    def __str__(self) -> str:
        return (", ".join(map(str, self.steps)) + ("  fast" if self.fast else "")
                + (f"  {self.jump}" if self.jump else ""))


@dataclass
class CommandMap:
    name: str
    source: str
    short: dict[tuple[str, int], Action] = field(default_factory=dict)
    long: dict[tuple[str, int], Action] = field(default_factory=dict)

    def lookup(self, role: str, code: int) -> tuple[Action | None, Action | None]:
        return self.short.get((role, code)), self.long.get((role, code))

    def command_names(self) -> set[str]:
        return {s.command for a in (*self.short.values(), *self.long.values()) for s in a.steps}


class MapError(Exception):
    pass


def _parse_value(raw: str) -> Action | None:
    v = raw.strip().split("#", 1)[0] if not raw.strip().startswith('"') else raw.strip()
    flags = ""
    if v.startswith('"'):
        end = v.find('"', 1)
        if end < 0:
            raise MapError("missing closing quote")
        v, flags = v[1:end], v[end + 1:].split("#", 1)[0]
    else:
        # flags are words after the last command, e.g. "sim/x/y  fast"
        words = v.split()
        while words and _is_flag(words[-1]):
            flags = words.pop() + " " + flags
        v = " ".join(words)
    fast, jump, select = False, None, None
    for f in flags.split():
        if f.lower() == "fast":
            fast = True
        elif f.lower().startswith("jump="):
            jump = _parse_jump(f[5:])
        elif f.lower().startswith("jump_by="):
            select = f[8:]
            if not STEP_RE.match(select) or select.startswith("+"):
                raise MapError(f"bad jump_by '{select}' (expected a dataref name)")
        else:
            raise MapError(f"unknown flag '{f}' (expected fast, jump=dataref:step[:wrap] or jump_by=dataref)")
    if select:
        if not jump:
            raise MapError("jump_by= needs a jump= on the same line")
        jump = Jump(jump.dataref, jump.step, jump.wrap, select)
    elif jump and "|" in jump.dataref:
        raise MapError("jump=a|b|... (a choice of datarefs) needs jump_by=selector_dataref")
    v = v.strip()
    if v == "" or v.lower() == "unassigned":
        return None
    steps = []
    for part in v.split(","):
        m = STEP_RE.match(part.strip())
        if not m:
            raise MapError(f"bad command '{part.strip()}' (expected e.g. sim/GPS/g1000n1_ent, +cmd or cmd*3)")
        rep = int(m["rep"] or 1)
        if not 1 <= rep <= 50:
            raise MapError("repeat count must be 1-50")
        steps.append(Step(m["cmd"], bool(m["hold"]), rep))
    if jump and (len(steps) != 1 or steps[0].hold or steps[0].repeat != 1):
        raise MapError("jump= needs exactly one plain command")
    return Action(tuple(steps), fast, jump)


def _is_flag(word: str) -> bool:
    return word.lower() == "fast" or word.lower().startswith(("jump=", "jump_by="))


def _parse_jump(spec: str) -> Jump:
    parts = spec.split(":")
    if len(parts) not in (2, 3) or not all(c == "-" or STEP_RE.match(c) for c in parts[0].split("|")):
        raise MapError(f"bad jump '{spec}' (expected jump=dataref:step or jump=dataref:step:wrap)")
    try:
        step = float(parts[1])
        wrap = float(parts[2]) if len(parts) == 3 else None
    except ValueError:
        raise MapError(f"bad jump '{spec}': step and wrap must be numbers") from None
    if step == 0 or (wrap is not None and wrap <= 0):
        raise MapError(f"bad jump '{spec}': step must be non-zero and wrap positive")
    return Jump(parts[0], step, wrap)


def parse_map(text: str, name: str = "map", source: str = "<text>") -> tuple[CommandMap, list[str]]:
    """Parse map text. Returns the map and a list of warnings (bad lines are skipped)."""
    cmap = CommandMap(name, source)
    warnings: list[str] = []
    seen: set[str] = set()
    for lineno, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or (stripped.startswith("[") and stripped.endswith("]")):
            continue
        if "=" not in stripped:
            warnings.append(f"{source}:{lineno}: no '=' (ignored)")
            continue
        key, value = (s.strip() for s in stripped.split("=", 1))
        m = KEY_RE.match(key)
        if not m:
            warnings.append(f"{source}:{lineno}: '{key}' is not ROLE_XX or ROLE_XX_L (ignored)")
            continue
        try:
            action = _parse_value(value)
        except MapError as e:
            warnings.append(f"{source}:{lineno}: {key}: {e} (ignored)")
            continue
        norm = key.upper()
        if norm in seen:
            warnings.append(f"{source}:{lineno}: {key} defined again (this one wins)")
        seen.add(norm)
        target = cmap.long if m["long"] else cmap.short
        k = (m["role"].upper(), int(m["code"], 16))
        if action is None:
            target.pop(k, None)
        else:
            target[k] = action
    return cmap, warnings


def load_map(path: Path, name: str) -> tuple[CommandMap, list[str]]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as e:
        raise MapError(f"cannot read {path}: {e}") from None
    return parse_map(text, name, path.name)
