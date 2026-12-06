# Simionic G1000 → X-Plane 12 Bluetooth Bridge

Connects one or more Simionic SHB1000 G1000 bezels to X-Plane 12 over Bluetooth LE,
without an iPad and without plugins. It talks to X-Plane's built-in Web API
(REST + WebSocket on `localhost:8086`). It is an X-Plane port of the
[MSFS 2024 bridge](../Simionic-G1000-MSFS2024-Bluetooth-Bridge).

```
bezel(s) --BLE--> xpbridge --ws://localhost:8086--> X-Plane 12
```

## Requirements

- Windows 10/11 with Bluetooth LE (Linux/macOS should work but are untested)
- Python 3.11+
- X-Plane 12.1.4 or newer, on the same PC. The Web API only accepts local connections.
  In X-Plane, *Settings > Network > "Disable incoming traffic"* must be **off**.
- Bezels powered on and **not** connected to an iPad (a bezel takes one connection)

## Start

Double-click `run_bridge.bat`. The first run creates `.venv` and installs `bleak` and `websockets`.

Or by hand:

```
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python -m xpbridge                 # run
.venv\Scripts\python -m xpbridge --scan          # list nearby BLE devices
.venv\Scripts\python -m xpbridge --debug         # verbose logging
.venv\Scripts\python -m xpbridge --config other.toml
```

Start order doesn't matter. The bridge waits for X-Plane and for the bezels, and
reconnects either one whenever it drops, e.g. when X-Plane restarts or a bezel is
switched off and on.

## First run

1. Each bezel found flashes its backlight, and you're asked **(P)FD, (M)FD or (K) skip**.
2. Your answers are saved in `known_devices.json`. Next time the bezels connect to
   their saved roles without asking. Set `"auto_reconnect": false` there to be asked again.
3. Load a flight. The bridge reads the aircraft (`acf_relative_path` dataref), picks a
   map, checks every command in it exists in X-Plane, and reports any that don't.

The backlight stays dark while X-Plane is not connected
(`backlight_off_without_sim` in `settings.toml`).

## Console keys

| Key | Action |
|---|---|
| `H` | Help |
| `?` | Status: X-Plane version, aircraft, active map, bezels |
| `1`–`4` / `0` | Backlight brightness / off |
| `C` | Toggle command echo (byte → command), to find the codes of your buttons |
| `A` | Assign a map to the current aircraft (remembered) |
| `M` | Reload map files from disk (edit a map while flying) |
| `L` | Set bezel roles (each bezel flashes while asked) |
| `R` | Reconnect bezels and X-Plane, and scan for new bezels |
| `Q` | Quit |

## Configuration

| File | Who edits | What |
|---|---|---|
| `settings.toml` | you | X-Plane port, BLE name and UUIDs, backlight, long press, list of maps |
| `maps/*.map` | you | which X-Plane command each bezel button or knob triggers |
| `known_devices.json` | app (you may edit) | bezel addresses and roles |
| `aircraft_maps.json` | app (you may edit) | which map each aircraft uses |

### Map files

```
PFD_44   = sim/GPS/g1000n1_hdg_up            # byte 0x44 from the PFD bezel
PFD_38_L = sim/GPS/g1000n1_nose_up*5         # long press: 5 steps
PFD_C4   = +sim/GPS/g1000n1_pan_right        # held until the button is released
PFD_D6   = "sim/a/cmd, sim/b/cmd*2"          # several commands in order
PFD_58   = unassigned
PFD_66   = sim/GPS/g1000n1_baro_up  fast     # opt in to knob acceleration
PFD_44   = sim/GPS/g1000n1_hdg_up  jump=sim/cockpit2/autopilot/heading_dial_deg_mag_pilot:+1:360
```

- `ROLE` is `PFD` or `MFD`. `XX` is the byte the bezel sends, in hex. Press `[C]` to see the bytes.
- A button sends `XX` on press and `XX+1` on release. Release bytes need no entry.
- With a `_L` entry, the short command fires on release, and the long one fires after `long_press_ms`.
- Every click sends exactly one step, unless the line has `fast`. Then each click counts ×2
  once clicks arrive at 25 a second or faster (`fast_turn_*` settings). The shipped map uses
  it on HDG and CRS only, because the SHB1000 loses about half its detents on fast turns: a half turn
  reports 16 clicks when turned slowly but 8–9 when turned fast.
  On `fast` lines, the bridge also ignores a stray 1–2 clicks in the wrong direction
  while the knob is spinning fast (encoder bounce). A real reversal, after a stop, is unaffected.

### Fast knob turns

- **Batched clicks:** when a knob is turned quickly, the bezel batches several clicks into one
  Bluetooth packet (e.g. `27 27 27 27`), and every click counts.
- **Frame limit:** X-Plane accepts a given command at most once per frame. Repeats are spaced
  by the live frame time (`sim/time/framerate_period`) × `frame_spacing_factor`. At 36 fps that
  is about 36 knob steps per second.
- **No overshoot:** if you spin faster than that, clicks that have waited longer than
  `max_lag_ms` are dropped, so the bug stops when your hand stops.

**HDG never drops clicks.** Its map lines carry
`jump=sim/cockpit2/autopilot/heading_dial_deg_mag_pilot:+1:360`.
1. Slow turns are normal commands.
2. Once its clicks back up for `jump_after_ms` (a fast spin), the bridge reads the bug once
   and writes `start + clicks` (wrapping at 360) directly, at most once per frame.
3. After `jump_rest_ms` without turning, it goes back to commands.

Live test: 180 clicks at 30/s moved the bug exactly 180° (3 by command, 177 written
directly), and 180 back returned it to the start.

**CRS works the same way, following the CDI.** The course it sets depends on the CDI source,
so its lines list one dataref per source and name the selector:
`jump=…/nav1_obs_deg_mag_pilot|…/nav2_obs_deg_mag_pilot|-:+1:360  jump_by=…/HSI_source_select_pilot`.
The selector's value at the start of a fast turn (0 = NAV1, 1 = NAV2, 2 = GPS) picks the dataref.
`-` means no direct write: with the CDI on GPS, CRS only sends commands, so a fast turn can never
change the flight plan's desired track. As on a real G1000, CRS does nothing in GPS mode
unless OBS is on: press CDI to switch to a NAV source.

Measured on X-Plane 12.4.4 at a 28 ms frame time: 10 presses 10 ms apart registered 5 times;
30 ms apart, all 10 registered.

`maps/laminar_g1000.map` targets X-Plane's built-in G1000 (`sim/GPS/g1000n1_*` for
the PFD, `g1000n3_*` for the MFD), as used by the default Cessna 172 SP G1000. Every
command in it was checked against X-Plane 12.4.4's `Commands.txt`.
`maps/template.map` lists every bezel code with the syntax, as a start for other aircraft.

### Map selection per aircraft

When an aircraft loads, the bridge picks a map in this order:
1. the map remembered for that `.acf` in `aircraft_maps.json`
2. a `[[maps]]` entry whose `aircraft` patterns match the `.acf` path
3. the map of a similar aircraft you've flown before
4. `default_map`

The bridge remembers the choice. Press `[A]` to change it.

## Differences from the MSFS bridge

- Not ported: Orbiter, the refuel reminder, the VS+FLC role swap. eXcellerate
  (sim-rate control) is planned for a later version.
- Planned for v2: an X-Plane plugin that loads with the sim. It would run commands
  directly inside X-Plane, which may remove the once-per-frame limit.
- Holding a button can hold the X-Plane command (`+command`), because the Web API
  supports real press and release.
- On the built-in G1000, X-Plane has no command for the ALT knob push, so it's unassigned.
- The Laminar C172's 3D G1000 knobs and buttons don't animate, even with the mouse,
  so bezel input can't make them move in that aircraft.
- The MFD's NAV/HDG/AP/ALT/softkeys drive the `g1000n3` (MFD) unit.

## Development

```
.venv\Scripts\pip install pytest
.venv\Scripts\python -m pytest
```

`tests/test_xplane_client.py` runs the client against a fake X-Plane Web API,
including the sim going away and coming back.

| Module | Role |
|---|---|
| `xpbridge/bezels.py` | BLE scanning, connection supervision, backlight |
| `xpbridge/dispatcher.py` | bytes → actions: fast turns, long press, hold/release |
| `xpbridge/xplane.py` | Web API client, command/dataref ID lookup, reconnects |
| `xpbridge/command_map.py` | `.map` parser |
| `xpbridge/app.py` | wiring, per-aircraft maps, console keys |

## Tuning (development)

Timing and knob-handling values (reconnect delays, frame pacing, `max_lag_ms`,
`jump_after_ms`, `fast_turn_*`, `bounce_*` and so on) are decided in
`xpbridge/config.py`, each with a comment saying why. They are deliberately left
out of the shipped `settings.toml`. To try a different value, add the key under
its section, e.g.

```toml
[bezel]
fast_turn_ms_1 = 45
```


## Licence

MIT, see [LICENSE](LICENSE).
