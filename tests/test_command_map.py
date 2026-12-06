from pathlib import Path

from xpbridge.command_map import Step, load_map, parse_map

ROOT = Path(__file__).resolve().parent.parent


def test_basic_syntax():
    cmap, warnings = parse_map("""
# comment
[PFD]
PFD_4A = sim/GPS/g1000n1_nav_ff
PFD_38 = "sim/GPS/g1000n1_nose_up"
PFD_38_L = sim/GPS/g1000n1_nose_up*5
pfd_c4 = +sim/GPS/g1000n1_pan_right   # inline comment
MFD_D6 = "+sim/GPS/g1000n3_clr, sim/a/b*2"
PFD_58 = unassigned
PFD_59 = ""
""")
    assert warnings == []
    short, long = cmap.lookup("PFD", 0x38)
    assert short.steps == (Step("sim/GPS/g1000n1_nose_up"),)
    assert long.steps == (Step("sim/GPS/g1000n1_nose_up", repeat=5),)
    assert cmap.lookup("PFD", 0xC4)[0].steps == (Step("sim/GPS/g1000n1_pan_right", hold=True),)
    assert cmap.lookup("MFD", 0xD6)[0].steps == (Step("sim/GPS/g1000n3_clr", hold=True), Step("sim/a/b", repeat=2))
    assert cmap.lookup("PFD", 0x58) == (None, None)
    assert cmap.lookup("PFD", 0x4B) == (None, None)


def test_bad_lines_warn_and_skip():
    cmap, warnings = parse_map("PFD_ZZ = x\nPFD_4A = bad command!\nnonsense\nPFD_4A = a/b\nPFD_4A = a/c\n")
    assert len(warnings) == 4
    assert cmap.lookup("PFD", 0x4A)[0].steps == (Step("a/c"),)


def test_shipped_maps_parse_cleanly():
    for name in ("laminar_g1000.map", "template.map"):
        cmap, warnings = load_map(ROOT / "maps" / name, name)
        assert warnings == [], warnings
    cmap, _ = load_map(ROOT / "maps" / "laminar_g1000.map", "x")
    assert len(cmap.short) == 2 * 72   # 73 codes per role, ALT knob push unassigned
    assert all(c.startswith(("sim/GPS/g1000n1_", "sim/GPS/g1000n3_", "sim/systems/")) for c in cmap.command_names())
    # HDG knobs jump the heading bug when turned faster than X-Plane can follow
    for role in ("PFD", "MFD"):
        up, down = cmap.lookup(role, 0x44)[0].jump, cmap.lookup(role, 0x45)[0].jump
        assert up.dataref == down.dataref == "sim/cockpit2/autopilot/heading_dial_deg_mag_pilot"
        assert (up.step, down.step, up.wrap) == (1, -1, 360)
    # PFD uses unit n1, MFD n3
    assert cmap.lookup("PFD", 0xB4)[0].steps[0].command == "sim/GPS/g1000n1_ent"
    assert cmap.lookup("MFD", 0xB4)[0].steps[0].command == "sim/GPS/g1000n3_ent"


def test_fast_flag():
    cmap, warnings = parse_map(
        'PFD_44 = sim/a  fast\n'
        'PFD_45 = "sim/b*2" fast  # c\n'
        'PFD_46 = sim/c\n'
        'PFD_47 = sim/d slow\n')
    assert len(warnings) == 1
    assert cmap.lookup("PFD", 0x44)[0].fast and cmap.lookup("PFD", 0x45)[0].fast
    assert not cmap.lookup("PFD", 0x46)[0].fast


def test_shipped_map_accelerates_hdg_only():
    cmap, _ = load_map(ROOT / "maps" / "laminar_g1000.map", "x")
    fast = sorted((r, c) for (r, c), a in cmap.short.items() if a.fast)
    assert fast == [("MFD", 0x44), ("MFD", 0x45), ("MFD", 0x68), ("MFD", 0x69),
                    ("PFD", 0x44), ("PFD", 0x45), ("PFD", 0x68), ("PFD", 0x69)]


def test_shipped_crs_jump_follows_cdi_source():
    cmap, _ = load_map(ROOT / "maps" / "laminar_g1000.map", "x")
    j = cmap.lookup("PFD", 0x68)[0].jump
    assert j.select == "sim/cockpit2/radios/actuators/HSI_source_select_pilot"
    assert j.target(0) == "sim/cockpit2/radios/actuators/nav1_obs_deg_mag_pilot"
    assert j.target(1) == "sim/cockpit2/radios/actuators/nav2_obs_deg_mag_pilot"
    assert j.target(2) is None       # GPS: commands only
    assert j.target(7) is None


def test_jump_by_syntax_errors():
    cmap, w = parse_map("PFD_68 = sim/a  jump=sim/x|sim/y:+1:360\n"   # choices without jump_by
                        "PFD_69 = sim/b  jump_by=sim/sel\n"            # jump_by without jump
                        "PFD_6A = sim/c  jump=sim/x|-:+1  jump_by=sim/sel\n")
    assert len(w) == 2
    assert cmap.lookup("PFD", 0x6A)[0].jump.target(1) is None
