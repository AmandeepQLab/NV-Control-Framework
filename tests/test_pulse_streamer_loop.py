"""Exact-period looped sequences for the lock-in reference (no hardware).

The real SwabianPulseStreamer is driven with a fake SDK object recording
what would be streamed: exact period (no 1 us tail), relays held, MW ch2
LOW, infinite repeat, outputs back to their persistent levels on stop, and
a relay change during the loop re-streaming it.
"""

import unittest

from pulsestreamer import PulseStreamer

from hardware.pulse_streamer.loop_sequence import (
    compile_loop, frequency_hz, reference_period_ns, square_wave,
)
from hardware.pulse_streamer.sim_pulse_streamer import SimPulseStreamer
from hardware.pulse_streamer.swabian_pulse_streamer import SwabianPulseStreamer

CHANNELS = {"greenLaser": 1, "MW": 2, "flipMF_Z": 3, "lockInReference": 4,
            "detector": 5, "flipMF_X": 6, "flipMF_Y": 7}


class FakeSequence:
    def __init__(self):
        self.digital = {}

    def setDigital(self, channel, pattern):
        self.digital[channel] = list(pattern)


class FakePS:
    def __init__(self):
        self.streams = []
        self.constants = []

    def createSequence(self):
        return FakeSequence()

    def stream(self, seq, n_runs=PulseStreamer.REPEAT_INFINITELY, final=None):
        self.streams.append((seq, n_runs, final))

    def constant(self, state):
        self.constants.append(state)


def _mask(state):
    """Bitmask of the channels HIGH in a pulsestreamer OutputState."""
    return state.getData()[0]


def _swabian(relays=(6,)):
    ps = SwabianPulseStreamer("0.0.0.0", channel_map=CHANNELS)
    ps.ps = FakePS()
    for channel in relays:
        ps.set_digital_output(channel, True)
    return ps


class CompileLoopTests(unittest.TestCase):
    def test_period_from_frequency(self):
        self.assertEqual(reference_period_ns(1037.0), 964320)
        self.assertEqual(reference_period_ns(10_000.0), 100_000)
        self.assertAlmostEqual(frequency_hz(964320), 1037.0002, places=4)
        for bad in (0, -1, float("nan"), "x", 1e10):
            with self.assertRaises(ValueError):
                reference_period_ns(bad)

    def test_exact_period_relays_held_mw_low(self):
        persistent = {ch: ch in (6, 3) for ch in CHANNELS.values()}
        period = 964321  # odd: any whole ns
        compiled = compile_loop(period, {4: square_wave(period)}, persistent)
        for channel, pattern in compiled.items():
            self.assertEqual(sum(d for d, _ in pattern), period, channel)
        self.assertEqual(compiled[4], [(482160, 1), (482161, 0)])
        self.assertEqual(compiled[6], [(period, 1)])
        self.assertEqual(compiled[3], [(period, 1)])
        self.assertEqual(compiled[2], [(period, 0)])
        self.assertEqual(compiled[7], [(period, 0)])

    def test_windows_validated(self):
        persistent = {6: True, 4: False}
        with self.assertRaises(ValueError):
            compile_loop(1000, {6: [(0, 500)]}, persistent)  # relay
        for bad in ([(0, 0)], [(900, 200)], [(0, 500), (400, 100)]):
            with self.assertRaises(ValueError):
                compile_loop(1000, {4: bad}, persistent)
        self.assertEqual(compile_loop(1000, {4: [(100, 200), (500, 500)]}, persistent)[4],
                         [(100, 0), (200, 1), (200, 0), (500, 1)])


class SwabianLoopTests(unittest.TestCase):
    def test_start_streams_one_exact_period_forever(self):
        ps = _swabian(relays=(6, 7))
        actual = ps.start_reference_loop(1037.0, 4)
        self.assertAlmostEqual(actual, 1e9 / 964320)
        seq, n_runs, final = ps.ps.streams[-1]
        self.assertEqual(n_runs, PulseStreamer.REPEAT_INFINITELY)
        for channel, pattern in seq.digital.items():
            self.assertEqual(sum(d for d, _ in pattern), 964320, channel)
        self.assertEqual(seq.digital[4], [(482160, 1), (482160, 0)])
        self.assertEqual(seq.digital[2], [(964320, 0)])
        self.assertEqual(seq.digital[6], [(964320, 1)])
        self.assertEqual(seq.digital[7], [(964320, 1)])
        self.assertEqual(_mask(final), (1 << 6) | (1 << 7))
        self.assertTrue(ps.loop_active())

    def test_stop_returns_to_persistent_levels(self):
        ps = _swabian(relays=(6,))
        ps.start_reference_loop(1037.0, 4)
        ps.stop_loop()
        self.assertFalse(ps.loop_active())
        self.assertEqual(len(ps.ps.constants), 1)
        self.assertEqual(_mask(ps.ps.constants[0]), 1 << 6)  # relay kept, ch4/ch2 LOW
        ps.stop_loop()  # no loop: nothing sent
        self.assertEqual(len(ps.ps.constants), 1)

    def test_relay_change_during_loop_restreams_it(self):
        ps = _swabian(relays=())
        ps.start_reference_loop(1037.0, 4)
        ps.set_digital_output(7, True)
        ps.sync_outputs()
        seq, n_runs, _ = ps.ps.streams[-1]
        self.assertEqual(seq.digital[7], [(964320, 1)])
        self.assertEqual(seq.digital[4], [(482160, 1), (482160, 0)])
        self.assertEqual(n_runs, PulseStreamer.REPEAT_INFINITELY)
        self.assertTrue(ps.loop_active())

    def test_experiment_stream_ends_the_loop_with_a_warning(self):
        ps = _swabian()
        ps.start_reference_loop(1037.0, 4)
        with self.assertLogs("hardware.pulse_streamer.swabian_pulse_streamer", "WARNING"):
            ps.reset_outputs()
        self.assertFalse(ps.loop_active())

    def test_close_ends_loop_without_warning(self):
        ps = _swabian()
        ps.start_reference_loop(1037.0, 4)
        ps.close()
        self.assertIsNone(ps.loop)


class SimLoopTests(unittest.TestCase):
    def test_parity_with_the_real_driver(self):
        real = _swabian(relays=(6,))
        sim = SimPulseStreamer(channel_map=CHANNELS)
        sim.set_digital_output(6, True)
        real.start_reference_loop(1037.0, 4)
        sim.start_reference_loop(1037.0, 4)
        self.assertEqual(sim.loop_patterns, real.ps.streams[-1][0].digital)
        self.assertEqual(sim.loop["period_ns"], real.loop["period_ns"])
        sim.stop_loop()
        self.assertEqual(sim.last_constant[6], 1)
        self.assertEqual(sim.last_constant[4], 0)
        self.assertEqual(sim.last_constant[2], 0)


if __name__ == "__main__":
    unittest.main()
