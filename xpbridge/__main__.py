"""Entry point: python -m xpbridge [--config settings.toml] [--scan] [--debug]"""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path

from .config import ConfigError, load_settings


def _default_config() -> Path:
    here = Path("settings.toml")
    if here.exists():
        return here
    return Path(__file__).resolve().parent.parent / "settings.toml"


def _setup_logging(debug: bool, log_file: Path | None) -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    if log_file:
        handlers.append(logging.FileHandler(log_file, encoding="utf-8"))
    logging.basicConfig(level=logging.DEBUG if debug else logging.INFO,
                        format="%(asctime)s.%(msecs)03d %(message)s", datefmt="%H:%M:%S", handlers=handlers, force=True)
    for noisy in ("bleak", "websockets", "asyncio"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


async def _scan(timeout: float) -> None:
    from bleak import BleakScanner
    print(f"Scanning {timeout:.0f}s for Bluetooth LE devices...")
    found = await BleakScanner.discover(timeout=timeout, return_adv=True)
    for address, (dev, adv) in sorted(found.items(), key=lambda kv: -kv[1][1].rssi):
        print(f"  {address}  RSSI {adv.rssi:4d}  {adv.local_name or dev.name or ''}")
    if not found:
        print("  nothing found - is Bluetooth on?")


def main() -> int:
    ap = argparse.ArgumentParser(prog="xpbridge", description="Simionic G1000 bezels -> X-Plane 12 bridge")
    ap.add_argument("--config", type=Path, default=None, help="settings file (default: settings.toml)")
    ap.add_argument("--scan", action="store_true", help="list nearby Bluetooth LE devices and exit")
    ap.add_argument("--debug", action="store_true", help="verbose logging")
    args = ap.parse_args()

    try:
        settings = load_settings(args.config or _default_config())
    except ConfigError as e:
        _setup_logging(False, None)
        logging.error("Config error: %s", e)
        return 2
    log_file = settings.resolve(settings.general.log_file) if settings.general.log_file else None
    _setup_logging(args.debug, log_file)

    if args.scan:
        asyncio.run(_scan(settings.bezel.scan_timeout_sec))
        return 0

    from .app import App
    logging.info("Simionic G1000 -> X-Plane bridge. Config: %s", settings.path)
    try:
        asyncio.run(App(settings).run())
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
