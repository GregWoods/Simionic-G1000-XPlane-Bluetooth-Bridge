"""Settings (settings.toml, hand-edited) and state files (JSON, written by the app)."""
from __future__ import annotations

import dataclasses
import json
import logging
import tomllib
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

ROLES = ("PFD", "MFD")


# Every field below can be set in settings.toml under its section. The shipped
# settings.toml only lists the user-facing ones; the fields under "Tuning" are
# decided here, from measurements, and are left out of it on purpose. During
# development, override one by adding its key to the section in settings.toml.


@dataclass
class GeneralSettings:
    default_map: str = "laminar_g1000"
    print_commands: bool = False
    log_file: str = ""
    # Tuning
    known_devices_file: str = "known_devices.json"
    aircraft_maps_file: str = "aircraft_maps.json"


@dataclass
class XPlaneSettings:
    port: int = 8086
    # Tuning
    host: str = "127.0.0.1"           # not "localhost": on Windows it tries IPv6 first, +2 s per request
    api_version: str = "v2"           # X-Plane 12.1.4+
    reconnect_min_sec: float = 1.0
    reconnect_max_sec: float = 10.0
    # X-Plane takes a command at most once per frame, so repeats of the same
    # command are spaced by the live frame time x this factor
    frame_spacing_factor: float = 1.3
    fallback_spacing_ms: int = 50     # until the frame time is known
    max_lag_ms: int = 400             # knob clicks waiting longer are dropped (no overshoot)
    jump_after_ms: int = 100          # jump= knobs: backlog age that switches to direct writes
    jump_rest_ms: int = 300           # ...and the pause that switches back to commands


@dataclass
class BezelSettings:
    name_filter: str = "SHB1000"
    characteristic_uuid: str = "f62a9f56-f29e-48a8-a317-47ee37a58999"
    brightness_characteristic_uuid: str = "f62a9f56-f29e-48a8-a317-47ee37a58999"
    default_brightness: int = 4
    backlight_off_without_sim: bool = True
    long_press_ms: int = 1000
    # Tuning
    scan_timeout_sec: float = 10.0
    reconnect_min_sec: float = 2.0
    reconnect_max_sec: float = 20.0
    # Knob acceleration (map lines marked "fast" only). The SHB1000 reports
    # detents exactly up to ~20/s but loses about half on fast turns (measured:
    # a half turn = 16 clicks slow, 8-9 fast). The clicks it does send then
    # arrive at 25+/s, so x2 there restores the movement.
    new_turn_pause_ms: int = 500      # a knob pause longer than this starts a new turn
    fast_turn_ms_1: int = 40          # avg ms per click at or below which (25+/s) ...
    fast_turn_steps_1: int = 2        # ... each click counts this many steps
    fast_turn_ms_2: int = 0           # optional second, faster band, 0 = off
    fast_turn_steps_2: int = 3
    # Bounce filter (fast lines only): at speed the encoder sometimes reports 1-2
    # clicks the wrong way mid-turn (5-10% of fast-turn clicks). A real reversal
    # needs a stop first, which takes well over this window.
    bounce_max_clicks: int = 2
    bounce_window_ms: int = 150


@dataclass
class MapDef:
    id: str
    name: str
    file: Path
    aircraft: list[str] = field(default_factory=list)


@dataclass
class Settings:
    path: Path
    general: GeneralSettings
    xplane: XPlaneSettings
    bezel: BezelSettings
    maps: dict[str, MapDef]

    @property
    def base_dir(self) -> Path:
        return self.path.parent

    def resolve(self, name: str) -> Path:
        p = Path(name)
        return p if p.is_absolute() else self.base_dir / p


class ConfigError(Exception):
    pass


def _fill(cls, section: str, data: dict[str, Any]):
    """Build a dataclass from a TOML table, warning about unknown keys and checking types."""
    known = {f.name: f for f in dataclasses.fields(cls)}
    kwargs = {}
    for key, value in data.items():
        if key not in known:
            log.warning("settings: unknown key [%s] %s (ignored)", section, key)
            continue
        default = known[key].default
        if isinstance(default, bool) and not isinstance(value, bool):
            raise ConfigError(f"[{section}] {key} must be true or false")
        if isinstance(default, (int, float)) and not isinstance(default, bool):
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                raise ConfigError(f"[{section}] {key} must be a number")
            value = type(default)(value)
        if isinstance(default, str) and not isinstance(value, str):
            raise ConfigError(f"[{section}] {key} must be a string")
        kwargs[key] = value
    return cls(**kwargs)


def load_settings(path: Path) -> Settings:
    path = path.resolve()
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"settings file not found: {path}") from None
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path.name}: {e}") from None

    general = _fill(GeneralSettings, "general", raw.get("general", {}))
    xplane = _fill(XPlaneSettings, "xplane", raw.get("xplane", {}))
    bezel = _fill(BezelSettings, "bezel", raw.get("bezel", {}))
    if not 0 <= bezel.default_brightness <= 4:
        raise ConfigError("[bezel] default_brightness must be 0-4")

    maps: dict[str, MapDef] = {}
    for i, m in enumerate(raw.get("maps", [])):
        try:
            map_id, name, file = m["id"], m.get("name", m["id"]), m["file"]
        except KeyError as e:
            raise ConfigError(f"[[maps]] entry {i + 1} is missing {e}") from None
        if map_id in maps:
            raise ConfigError(f"[[maps]] id '{map_id}' is used twice")
        aircraft = m.get("aircraft", [])
        if not isinstance(aircraft, list):
            raise ConfigError(f"[[maps]] '{map_id}': aircraft must be a list of strings")
        maps[map_id] = MapDef(map_id, name, Path(file), [str(a) for a in aircraft])
    for key in raw:
        if key not in ("general", "xplane", "bezel", "maps"):
            log.warning("settings: unknown section [%s] (ignored)", key)

    settings = Settings(path, general, xplane, bezel, maps)
    for m in maps.values():
        m.file = settings.resolve(str(m.file))
    if not maps:
        raise ConfigError("settings: no [[maps]] defined")
    if general.default_map not in maps:
        raise ConfigError(f"[general] default_map '{general.default_map}' is not a [[maps]] id")
    return settings


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _read_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        log.error("could not read %s (%s); starting with an empty one", path.name, e)
        return default


def _write_json(path: Path, data) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(path)


@dataclass
class KnownDevice:
    address: str
    name: str = ""
    role: str = ""
    auto_reconnect: bool = True
    last_connected: str = "never"


class KnownDevices:
    """known_devices.json: bezels seen before, with their role."""

    def __init__(self, path: Path):
        self.path = path
        self.devices: dict[str, KnownDevice] = {}
        for d in _read_json(path, {"devices": []}).get("devices", []):
            if d.get("address"):
                fields = {k: v for k, v in d.items() if k in KnownDevice.__dataclass_fields__}
                fields["address"] = fields["address"].upper()
                self.devices[fields["address"]] = KnownDevice(**fields)

    def get(self, address: str) -> KnownDevice | None:
        return self.devices.get(address.upper())

    def upsert(self, address: str, **changes) -> KnownDevice:
        address = address.upper()
        dev = self.devices.setdefault(address, KnownDevice(address))
        for k, v in changes.items():
            setattr(dev, k, v)
        self.save()
        return dev

    def mark_connected(self, address: str, name: str) -> None:
        self.upsert(address, name=name or self.devices.get(address.upper(), KnownDevice("")).name,
                    last_connected=_now())

    def save(self) -> None:
        _write_json(self.path, {"devices": [dataclasses.asdict(d) for d in self.devices.values()]})


class AircraftMaps:
    """aircraft_maps.json: which map each aircraft (.acf path) uses."""

    def __init__(self, path: Path):
        self.path = path
        self.entries: dict[str, dict] = _read_json(path, {}).get("aircraft", {})

    def get(self, acf_path: str) -> str | None:
        e = self.entries.get(acf_path)
        return e.get("map_id") if e else None

    def set(self, acf_path: str, ui_name: str, map_id: str) -> None:
        self.entries[acf_path] = {"name": ui_name, "map_id": map_id, "last_used": _now()}
        _write_json(self.path, {"aircraft": self.entries})

    def touch(self, acf_path: str) -> None:
        if acf_path in self.entries:
            self.entries[acf_path]["last_used"] = _now()
            _write_json(self.path, {"aircraft": self.entries})
