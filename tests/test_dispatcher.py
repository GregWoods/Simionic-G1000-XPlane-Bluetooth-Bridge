from xpbridge.command_map import parse_map
from xpbridge.config import BezelSettings
from xpbridge.dispatcher import Dispatcher

MAP = """
PFD_44 = hdg_up  fast
PFD_45 = hdg_down  fast
PFD_50 = nav_up
PFD_4A = nav_ff
PFD_38 = nose_up
PFD_38_L = nose_up*5
PFD_4E_L = avionics
PFD_C4 = +pan_right
"""


class Sink:
    def __init__(self):
        self.calls = []
        self.jumps = []

    def fire(self, cmd, jump=None):
        self.calls.append(("fire", cmd))
        self.jumps.append(jump)

    def hold(self, cmd, active):
        self.calls.append(("hold", cmd, active))


class Timers:
    def __init__(self):
        self.pending = []

    def call_later(self, delay, fn):
        timers = self

        class H:
            def cancel(self):
                if entry in timers.pending:
                    timers.pending.remove(entry)
        entry = (delay, fn)
        self.pending.append(entry)
        return H()

    def run_all(self):
        while self.pending:
            self.pending.pop(0)[1]()


def make():
    t = [0.0]
    sink, timers = Sink(), Timers()
    d = Dispatcher(BezelSettings(fast_turn_ms_1=250, fast_turn_steps_1=2, fast_turn_ms_2=130, fast_turn_steps_2=5), sink, clock=lambda: t[0], call_later=timers.call_later)
    d.command_map = parse_map(MAP)[0]
    return d, sink, timers, t


def test_slow_turns_send_one_step():
    d, sink, _, t = make()
    for i in range(3):
        t[0] = i * 0.6
        d.on_input("A", "PFD", 0x44)
    assert sink.calls == [("fire", "hdg_up")] * 3


def test_fast_turn_accelerates():
    d, sink, _, t = make()
    for i in range(4):
        t[0] = i * 0.1          # 100 ms apart -> "fast" (<=130 ms) -> 5 steps
        d.on_input("A", "PFD", 0x44)
    # first click can't be judged (x1), then the turn is fast: catch-up makes it 4 x 5
    assert sink.calls.count(("fire", "hdg_up")) == 4 * 5


def test_brisk_turn_two_steps():
    d, sink, _, t = make()
    for i in range(2):
        t[0] = i * 0.2
        d.on_input("A", "PFD", 0x44)
    assert sink.calls.count(("fire", "hdg_up")) == 2 * 2   # incl. catch-up of the first click


def test_button_presses_never_accelerate():
    d, sink, _, t = make()
    for i in range(4):
        t[0] = i * 0.1
        d.on_input("A", "PFD", 0x4A)       # press
        t[0] += 0.02
        d.on_input("A", "PFD", 0x4B)       # release resets the history
    assert sink.calls == [("fire", "nav_ff")] * 4


def test_short_press_with_long_mapping_fires_on_release():
    d, sink, timers, _ = make()
    d.on_input("A", "PFD", 0x38)
    assert sink.calls == []
    d.on_input("A", "PFD", 0x39)
    assert sink.calls == [("fire", "nose_up")]
    assert timers.pending == []


def test_long_press_fires_long_only():
    d, sink, timers, _ = make()
    d.on_input("A", "PFD", 0x38)
    timers.run_all()
    d.on_input("A", "PFD", 0x39)
    assert sink.calls == [("fire", "nose_up")] * 5


def test_long_only_mapping_short_press_does_nothing():
    d, sink, _, _ = make()
    d.on_input("A", "PFD", 0x4E)
    d.on_input("A", "PFD", 0x4F)
    assert sink.calls == []


def test_hold_until_release():
    d, sink, _, _ = make()
    d.on_input("A", "PFD", 0xC4)
    assert sink.calls == [("hold", "pan_right", True)]
    d.on_input("A", "PFD", 0xC5)
    assert sink.calls[-1] == ("hold", "pan_right", False)


def test_device_lost_releases_holds():
    d, sink, _, _ = make()
    d.on_input("A", "PFD", 0xC4)
    d.device_lost("A")
    assert sink.calls[-1] == ("hold", "pan_right", False)


def test_roles_are_separate():
    d, sink, _, _ = make()
    d.on_input("B", "MFD", 0x44)   # not in map for MFD
    assert sink.calls == []


def test_batched_clicks_in_one_packet_all_count():
    d, sink, _, _ = make()
    d.on_packet("A", "PFD", bytes([0x44, 0x44, 0x44, 0x44]))
    assert sink.calls == [("fire", "hdg_up")] * 4


def test_mixed_packet_runs():
    d, sink, _, _ = make()
    d.on_packet("A", "PFD", bytes([0x44, 0x44, 0x45]))
    assert sink.calls == [("fire", "hdg_up")] * 2 + [("fire", "hdg_down")]


def test_acceleration_measured_per_click():
    d, sink, _, t = make()
    d.on_packet("A", "PFD", bytes([0x44] * 2))       # t=0: 2 clicks
    t[0] = 0.4
    d.on_packet("A", "PFD", bytes([0x44] * 2))       # 400 ms / 2 clicks = 200 ms per click -> brisk x2
    assert sink.calls.count(("fire", "hdg_up")) == 4 * 2  # first packet caught up to x2
    t[0] = 0.5
    sink.calls.clear()
    d.on_packet("A", "PFD", bytes([0x44] * 3))       # 500 ms / 5 clicks = 100 ms -> fast x5
    assert sink.calls.count(("fire", "hdg_up")) == 3 * 5 + 4 * 3  # earlier 4 clicks raised x2 -> x5


def test_no_acceleration_without_fast_flag():
    d, sink, _, t = make()
    for i in range(5):
        t[0] = i * 0.05                   # very fast turning
        d.on_packet("A", "PFD", bytes([0x50, 0x50]))
    assert sink.calls == [("fire", "nav_up")] * 10   # exactly one step per click


def test_jump_spec_passed_to_sink():
    d, sink, _, _ = make()
    d.command_map = parse_map("PFD_44 = hdg_up  jump=sim/hdg:+1:360")[0]
    d.on_packet("A", "PFD", bytes([0x44, 0x44]))
    assert sink.calls == [("fire", "hdg_up")] * 2
    assert sink.jumps[0].dataref == "sim/hdg" and sink.jumps[0].step == 1 and sink.jumps[0].wrap == 360


def test_shipped_defaults_double_only_at_25_clicks_per_second():
    t = [0.0]
    sink, timers = Sink(), Timers()
    d = Dispatcher(BezelSettings(), sink, clock=lambda: t[0], call_later=timers.call_later)
    d.command_map = parse_map(MAP)[0]
    # slow half turn as measured: 16 clicks in 0.8 s (50 ms/click) -> exact
    for i in range(4):
        t[0] = i * 0.2
        d.on_packet("A", "PFD", bytes([0x44] * 4))
    assert sink.calls.count(("fire", "hdg_up")) == 16
    # fast half turn as measured: 8 clicks in 0.25 s (~30 ms/click) -> doubled after the first packet
    sink.calls.clear()
    t[0] = 5.0
    d.on_packet("A", "PFD", bytes([0x44] * 3))
    for i, n in enumerate((3, 2), 1):
        t[0] = 5.0 + i * 0.09
        d.on_packet("A", "PFD", bytes([0x44] * n))
    assert sink.calls.count(("fire", "hdg_up")) == 8 * 2   # all 8 clicks doubled, no ramp


def test_catch_up_never_applies_to_slow_turns():
    d, sink, _, t = make()
    d.settings = BezelSettings()          # shipped thresholds: x2 at <= 40 ms/click
    for i in range(6):
        t[0] = i * 0.15                   # 3 clicks per 150 ms = 50 ms/click: slow
        d.on_packet("A", "PFD", bytes([0x44] * 3))
    assert sink.calls.count(("fire", "hdg_up")) == 18


def fast_dispatcher():
    t = [0.0]
    sink, timers = Sink(), Timers()
    d = Dispatcher(BezelSettings(), sink, clock=lambda: t[0], call_later=timers.call_later)
    d.command_map = parse_map(MAP)[0]
    return d, sink, t


def test_bounce_during_fast_turn_is_ignored():
    # recorded: 1 click, then 44 44 44 at 120 ms, then 45 45 44 another 120 ms later
    d, sink, t = fast_dispatcher()
    d.on_packet("A", "PFD", bytes([0x44]))
    t[0] = 0.08
    d.on_packet("A", "PFD", bytes([0x44] * 3))
    t[0] = 0.16
    d.on_packet("A", "PFD", bytes([0x45, 0x45, 0x44]))
    assert ("fire", "hdg_down") not in sink.calls
    assert sink.calls.count(("fire", "hdg_up")) == 5 * 2


def test_reversal_after_a_pause_is_not_bounce():
    d, sink, t = fast_dispatcher()
    d.on_packet("A", "PFD", bytes([0x44]))
    t[0] = 0.08
    d.on_packet("A", "PFD", bytes([0x44] * 3))
    t[0] = 0.40                       # stopped, then turned back
    d.on_packet("A", "PFD", bytes([0x45]))
    assert sink.calls.count(("fire", "hdg_down")) == 1


def test_slow_turn_reversal_is_never_filtered():
    d, sink, t = fast_dispatcher()
    d.on_packet("A", "PFD", bytes([0x44]))
    t[0] = 0.10
    d.on_packet("A", "PFD", bytes([0x44]))    # 100 ms/click: slow, x1
    t[0] = 0.15
    d.on_packet("A", "PFD", bytes([0x45]))
    assert sink.calls.count(("fire", "hdg_down")) == 1
