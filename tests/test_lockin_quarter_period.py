"""Quarter-period triggering for the heliCam C4 (no hardware).

The Pulse Streamer pattern (framework/lockin_reference.py): 4 x f_ref on
"lockInReference", the MW switch at f_ref with its edges on reference
rising edges, the start trigger on "lockInStartTrigger" (N x P, rising at
t_off, away from every reference edge), one pass N x P; with the option off
the pattern is the one before it existed. P rounded to a multiple of 4 ns;
divider / offset validation. The camera configuration against a fake node
map: the exact feature writes and their order in both modes, the
TriggerSelector back at FrameStart, the scaler written as Off in normal
mode; the read-back. The simulator. The Lock-in Camera window: the
controls and what they force, restart while the reference runs, the stale
background, the blocked change during a sweep, the mode unavailable without
"lockInStartTrigger", the wheel, the saved burst JSON and sweep HDF5.
"""

import json
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import h5py
from PyQt6.QtCore import QCoreApplication, QEvent
from PyQt6.QtWidgets import QApplication, QMessageBox

_APP = QApplication.instance() or QApplication(sys.argv[:1])

from framework import lockin_background as bgmod  # noqa: E402
from framework import lockin_reference as refmod  # noqa: E402
from framework import mw_chop as chop  # noqa: E402
from framework import pulse_streamer_use  # noqa: E402
from gui import close_confirmation  # noqa: E402
from gui.lockin_camera_window import LockInCameraWindow, QUARTER_PERIOD_LABEL  # noqa: E402
from gui.wheel_guard import install_wheel_guard, remove_wheel_guard  # noqa: E402
from hardware.lockin_camera.heliCam_c4 import HeliCamC4, read_back_text  # noqa: E402
from hardware.lockin_camera.settings import (  # noqa: E402
    LockInSettings, LockInTimeout, QuarterPeriodSettings, quarter_period_problem, validate,
)
from hardware.lockin_camera.sim_lockin_camera import SimLockInCamera  # noqa: E402
from hardware.microwave.sim_microwave import SimMicrowave  # noqa: E402
from hardware.pulse_streamer.loop_sequence import (  # noqa: E402
    compile_loop, frequency_hz, loop_reference_hz, quarter_period_ns, reference_period_ns,
    square_wave, start_trigger_problem,
)
from hardware.pulse_streamer.sim_pulse_streamer import SimPulseStreamer  # noqa: E402
from tests.test_lockin_camera_driver import (  # noqa: E402
    FakeCamera, FakeHarvester, FakeNodeMap, _device,
)
from tests.test_wheel_guard import wheel  # noqa: E402

START, LASER, MW, REF = 0, 1, 2, 4
CHANNELS = {"lockInStartTrigger": START, "greenLaser": LASER, "MW": MW, "flipMF_Z": 3,
            "lockInReference": REF, "detector": 5, "flipMF_X": 6, "flipMF_Y": 7}
RELAYS = {3: True, 6: False, 7: True}
F_REF = 1037.0002
P = 964_320
QUARTER = QuarterPeriodSettings(enabled=True, divider=8, offset_ns=60_000)
SHAPE = (24, 20)


def edges(pattern):
    """[(time_ns, new_level)] of a compiled channel pattern (level changes only)."""
    out, t, level = [], 0, None
    for duration, value in pattern:
        if value != level:
            out.append((t, value))
            level = value
        t += duration
    return out


def rising(pattern):
    return [t for t, level in edges(pattern) if level == 1]


def all_edges(pattern, length):
    """Every level change in the looping pattern, including the wrap at the
    end of the pass (a pattern ending at a different level than it starts)."""
    found = [t for t, _ in edges(pattern)]
    if pattern[0][1] == pattern[-1][1] and found and found[0] == 0:
        found = found[1:]   # no edge at t = 0 when the level continues over the wrap
    return found


def _wait(predicate, timeout_s=20.0):
    end = time.monotonic() + timeout_s
    while not predicate() and time.monotonic() < end:
        _APP.processEvents()
        time.sleep(0.002)
    _APP.processEvents()
    return predicate()


# ---------------------------------------------------------------------------
# Sequence builder
# ---------------------------------------------------------------------------

class SequenceBuilderTests(unittest.TestCase):

    def _quarter(self, phase=0, mw_on=True, quarter=QUARTER):
        pattern = refmod.build_reference_loop(
            quarter_period_ns(F_REF), REF, quarter=quarter, start_channel=START,
            mw_channel=MW, laser_channel=LASER, phase_deg=phase, mw_on=mw_on)
        return pattern, compile_loop(pattern.length_ns, pattern.windows, RELAYS)

    def test_periods_and_length_at_1037_0002_hz(self):
        pattern, compiled = self._quarter()
        self.assertEqual(pattern.period_ns, P)
        self.assertAlmostEqual(pattern.reference_hz, 1037.0002, places=4)
        self.assertEqual(pattern.length_ns, 7_714_560)
        for channel, steps in compiled.items():
            self.assertEqual(sum(d for d, _ in steps), 7_714_560, channel)
        ref = rising(compiled[REF])
        self.assertEqual(len(ref), 32)
        self.assertEqual({b - a for a, b in zip(ref, ref[1:])}, {241_080})
        self.assertEqual(ref[0], 0)
        mw = rising(compiled[MW])
        self.assertEqual(len(mw), 8)
        self.assertEqual({b - a for a, b in zip(mw, mw[1:])}, {964_320})
        self.assertEqual(rising(compiled[START]), [60_000])     # once per N x P pass
        self.assertEqual(edges(compiled[START]), [(0, 0), (60_000, 1), (60_000 + 3_857_280, 0)])
        self.assertEqual(compiled[LASER], [(7_714_560, 1)])
        for relay, level in RELAYS.items():
            self.assertEqual(compiled[relay], [(7_714_560, int(level))])

    def test_reference_is_a_50_percent_square_wave_at_4_f_ref(self):
        _pattern, compiled = self._quarter()
        steps = compiled[REF]
        self.assertEqual(set(steps), {(120_540, 1), (120_540, 0)})

    def test_mw_edges_coincide_with_reference_rising_edges(self):
        for phase in (0, 180):
            _pattern, compiled = self._quarter(phase=phase)
            ref_rising = set(rising(compiled[REF]))
            mw_edges = all_edges(compiled[MW], 7_714_560)
            self.assertEqual(len(mw_edges), 16)
            self.assertTrue(set(mw_edges) <= ref_rising | {7_714_560}, phase)
            self.assertEqual(rising(compiled[MW])[0], 0 if phase == 0 else P // 2)

    def test_no_start_trigger_edge_near_a_reference_edge(self):
        _pattern, compiled = self._quarter()
        ref = [t for t, _ in edges(compiled[REF])]
        for t in (60_000, 60_000 + 3_857_280):
            distance = min(abs(t - r) for r in ref + [7_714_560])
            self.assertGreaterEqual(distance, 5_000, t)

    def test_background_holds_only_the_mw_switch_low(self):
        _p, chopping = self._quarter()
        _p, held = self._quarter(mw_on=False)
        self.assertNotIn(MW, held)                       # persistent level: LOW
        for channel in (REF, START, LASER):
            self.assertEqual(held[channel], chopping[channel])

    def test_reference_only_loop_has_reference_and_start_trigger(self):
        pattern = refmod.build_reference_loop(quarter_period_ns(F_REF), REF, quarter=QUARTER,
                                              start_channel=START)
        self.assertEqual(set(pattern.windows), {REF, START})
        self.assertEqual(pattern.info()["reference_period_ns"], P)
        self.assertEqual(pattern.info()["reference_signal_period_ns"], P // 4)

    def test_option_off_equals_the_previous_pattern(self):
        period = reference_period_ns(1037.0)
        for phase in (0, 180):
            for mw_on in (True, False):
                pattern = refmod.build_reference_loop(
                    period, REF, start_channel=START, mw_channel=MW, laser_channel=LASER,
                    phase_deg=phase, mw_on=mw_on)
                self.assertEqual(pattern.windows,
                                 chop.chop_windows(period, REF, MW, LASER, phase, mw_on=mw_on))
                self.assertEqual(pattern.length_ns, period)
                self.assertIsNone(pattern.info())
        plain = refmod.build_reference_loop(period, REF, start_channel=START)
        self.assertEqual(plain.windows, {REF: square_wave(period)})

    def test_option_off_streams_exactly_as_before(self):
        """MwChop without quarter-period: start_loop(period, windows), no
        info, the start trigger channel not driven (held LOW)."""
        pulse = SimPulseStreamer(channel_map=CHANNELS)
        pulse.connect()
        mw = SimMicrowave()
        mw.connect()
        calls = []
        original = pulse.start_loop
        pulse.start_loop = lambda *args, **kwargs: (calls.append((args, kwargs)),
                                                    original(*args, **kwargs))[1]
        chopper = chop.MwChop(mw, pulse, CHANNELS, chop.MwChopSettings(enabled=True))
        chopper.start(1037.0)
        period = reference_period_ns(1037.0)
        self.assertEqual(calls, [((period, chop.chop_windows(period, REF, MW, LASER, 0)), {})])
        self.assertNotIn(START, pulse.loop["channels"])
        self.assertEqual(pulse.loop["info"], {})
        self.assertEqual(pulse.loop_patterns[START], [(period, 0)])   # held LOW
        chopper.stop()

    def test_quarter_chop_start_gate_and_record(self):
        pulse = SimPulseStreamer(channel_map=CHANNELS)
        pulse.connect()
        mw = SimMicrowave()
        mw.connect()
        chopper = chop.MwChop(mw, pulse, CHANNELS, chop.MwChopSettings(enabled=True),
                              quarter=QUARTER)
        actual = chopper.start(F_REF)
        self.assertAlmostEqual(actual, 1e9 / P)
        self.assertEqual(pulse.loop["period_ns"], 7_714_560)
        self.assertAlmostEqual(loop_reference_hz(pulse.loop), 1e9 / P)
        self.assertEqual(pulse.loop["channels"], frozenset({REF, MW, LASER, START}))
        chopper.gate_off()
        self.assertEqual(pulse.loop["channels"], frozenset({REF, LASER, START}))
        record = chopper.record()
        self.assertTrue(record["quarter_period"])
        self.assertEqual(record["reference_loop"]["mode"], refmod.QUARTER_PERIOD)
        self.assertEqual(record["reference_loop"]["start_trigger_offset_ns"], 60_000)
        chopper.gate_on()
        self.assertIn(MW, pulse.loop["channels"])
        # A relay change re-streams the loop with its description kept.
        pulse.set_digital_output(6, True)
        pulse.sync_outputs()
        self.assertEqual(pulse.loop["info"]["reference_period_ns"], P)
        chopper.stop()
        self.assertIsNone(pulse.loop)


class RoundingAndValidationTests(unittest.TestCase):

    def test_p_rounded_to_a_multiple_of_4_ns(self):
        self.assertEqual(quarter_period_ns(1037.0002), 964_320)
        self.assertEqual(frequency_hz(964_320), 1e9 / 964_320)
        self.assertEqual(quarter_period_ns(1e9 / 1_000_001.9), 1_000_000)
        self.assertEqual(quarter_period_ns(1e9 / 1_000_002.1), 1_000_004)
        self.assertEqual(reference_period_ns(1e9 / 1_000_002.1), 1_000_002)  # normal mode
        for f in (305.0, 997.3, 1037.0, 4321.7, 10_000.0, 77_777.7):
            period = quarter_period_ns(f)
            self.assertEqual(period % 4, 0, f)
            self.assertLessEqual(abs(period - 1e9 / f), 2, f)

    def test_bad_divider_refused(self):
        for divider in (1, 0, 65, -8):
            self.assertIn("divider N must be 2-64", start_trigger_problem(P, divider, 60_000))
        for divider in (2, 8, 64):
            self.assertIsNone(start_trigger_problem(P, divider, 60_000))

    def test_bad_offset_refused(self):
        quarter = P // 4
        cases = {
            0: "only 0 µs from an edge",
            quarter + 3_000: "only 3 µs",
            2 * quarter - 4_999: "only 4.999 µs",
            quarter // 2 + 1_000: "only 1 µs",         # the reference's falling edge
            P // 2: "below half a reference period",
            -1: "at least 0",
        }
        for offset, words in cases.items():
            problem = start_trigger_problem(P, 8, offset)
            self.assertIsNotNone(problem, offset)
            self.assertIn(words, problem, offset)
        self.assertIsNone(start_trigger_problem(P, 8, quarter + 5_000))
        self.assertIn("multiple of 4", start_trigger_problem(P + 2, 8, 60_000))

    def test_builder_and_settings_refuse_before_anything_is_sent(self):
        with self.assertRaises(ValueError):
            refmod.build_reference_loop(P, REF, quarter=QuarterPeriodSettings(True, 1, 60_000),
                                        start_channel=START)
        with self.assertRaises(ValueError):
            refmod.build_reference_loop(P, REF, quarter=QuarterPeriodSettings(True, 8, 1_000),
                                        start_channel=START)
        good = LockInSettings(reference_frequency_hz=F_REF).with_quarter_period()
        validate(good)
        for bad in (good.with_quarter_period(divider=65),
                    good.with_quarter_period(offset_ns=482_160)):
            with self.assertRaises(ValueError):
                validate(bad)
        from dataclasses import replace
        self.assertIn("External", quarter_period_problem(replace(good, reference_source="Internal")))
        self.assertIn("FI3", quarter_period_problem(replace(good, recording_trigger="FI2")))
        with self.assertRaises(ValueError):
            validate(LockInSettings(time_shift_us=500.0))

    def test_unavailable_without_start_trigger_channel(self):
        reason = refmod.quarter_period_unavailable({"lockInReference": 4})
        self.assertIn('"lockInStartTrigger"', reason)
        self.assertIn("setupInfo.json", reason)
        self.assertIn("FI3", reason)
        self.assertIsNone(refmod.quarter_period_unavailable(CHANNELS))
        pulse = SimPulseStreamer(channel_map={"lockInReference": 4, "MW": 2})
        pulse.connect()
        mw = SimMicrowave()
        mw.connect()
        chopper = chop.MwChop(mw, pulse, {"lockInReference": 4, "MW": 2},
                              chop.MwChopSettings(enabled=True), quarter=QUARTER)
        with self.assertRaises(RuntimeError) as caught:
            chopper.start(F_REF)
        self.assertIn("lockInStartTrigger", str(caught.exception))
        self.assertIsNone(pulse.loop)
        self.assertFalse(mw.is_rf_on())


# ---------------------------------------------------------------------------
# Camera configuration (fake node map)
# ---------------------------------------------------------------------------

class SelectedNodeMap(FakeNodeMap):
    """TriggerActivation per TriggerSelector entry too, as on the camera."""
    SELECTED_NODES = ("TriggerMode", "TriggerSource", "TriggerActivation")


class CameraConfigTests(unittest.TestCase):

    def setUp(self):
        import os
        handle, self.cti = tempfile.mkstemp(suffix=".cti")
        os.close(handle)
        self.addCleanup(os.remove, self.cti)
        camera = FakeCamera()
        camera.node_map = SelectedNodeMap()
        camera.remote_device.node_map = camera.node_map
        harvester = FakeHarvester([_device("145066")], camera)
        self.driver = HeliCamC4(serial_number="145066", cti_file=self.cti,
                                harvester_factory=lambda: harvester)
        self.driver.connect()
        self.nm = camera.node_map
        self.nm.log.clear()

    def _until_chunks(self):
        writes = self.nm.writes()
        return writes[:[n for n, _ in writes].index("ChunkModeActive")]

    def _common(self, f_ref):
        return [("DeviceOperationMode", "LockInCam"), ("Scan3dExtractionMethod", "rawIQ"),
                ("LockInSensitivity", 0.05), ("LockInTargetTimeConstantNPeriods", 10),
                ("LockInTargetBlankDurationNPeriods", 0), ("LockInCoupling", "AC"),
                ("LockInExpectedFrequencyDeviation", 2),
                ("LockInTargetReferenceFrequency", f_ref),
                ("AcquisitionBurstFrameCount", 20)]

    def test_quarter_period_writes_and_order(self):
        settings = LockInSettings(reference_frequency_hz=1e9 / P, settle_s=0).with_quarter_period()
        with self.assertLogs("hardware.lockin_camera.heliCam_c4", "INFO") as logs:
            rb = self.driver.configure(settings)
        self.assertEqual(self._until_chunks(), [
            ("TriggerSelector", "RecordingStart"), ("TriggerMode", "On"),
            ("TriggerSource", "FI3"), ("TriggerActivation", "RisingEdge"),
            ("TriggerSelector", "FrameStart"), ("TriggerMode", "On"),
            ("TriggerSource", "Software"),
            *self._common(1e9 / P),                         # target 1 x f_ref
            ("LockInReferenceSourceType", "External"),
            ("LockInReferenceFrequencyScaler", "DivideBy4"),
            ("LockInReferenceSourceSignal", "FI2"),
            ("LockInReferenceTimeShift", 0.0),
        ])
        selectors = [v for n, v in self.nm.writes() if n == "TriggerSelector"]
        self.assertEqual(selectors[-1], "FrameStart")
        self.assertEqual(self.nm.TriggerSelector.value, "FrameStart")
        self.nm.TriggerSelector.value = "FrameStart"
        self.assertEqual(self.nm.TriggerSource.value, "Software")   # acquire path's trigger
        for key, value in (("reference_frequency_scaler", "DivideBy4"),
                           ("reference_time_shift_us", 0.0),
                           ("recording_trigger_mode", "On"),
                           ("recording_trigger_source", "FI3"),
                           ("recording_trigger_activation", "RisingEdge"),
                           ("recording_trigger", "FI3"), ("quarter_period", True),
                           ("start_trigger_divider", 8), ("start_trigger_offset_ns", 60_000)):
            self.assertEqual(rb[key], value, key)
        line = [r.getMessage() for r in logs.records if r.levelname == "INFO"][-1]
        for words in ("scaler DivideBy4", "time shift 0 µs", "RecordingStart On FI3 RisingEdge",
                      "start trigger N 8, t_off 60000 ns", "External on FI2"):
            self.assertIn(words, line)

    def test_normal_external_writes_scaler_off_and_no_activation(self):
        settings = LockInSettings(reference_source="External", settle_s=0)
        rb = self.driver.configure(settings)
        self.assertEqual(self._until_chunks(), [
            ("TriggerSelector", "RecordingStart"), ("TriggerMode", "Off"),
            ("TriggerSelector", "FrameStart"), ("TriggerMode", "On"),
            ("TriggerSource", "Software"),
            *self._common(1037.0),
            ("LockInReferenceSourceType", "External"),
            ("LockInReferenceFrequencyScaler", "Off"),
            ("LockInReferenceSourceSignal", "FI2"),
            ("LockInReferenceTimeShift", 0.0),
        ])
        self.assertEqual(self.nm.TriggerSelector.value, "FrameStart")
        self.assertEqual((rb["reference_frequency_scaler"], rb["recording_trigger_mode"],
                          rb["quarter_period"], rb["start_trigger_divider"]),
                         ("Off", "Off", False, None))
        self.assertIn("scaler Off, time shift 0 µs, RecordingStart Off", read_back_text(rb))

    def test_normal_internal_resets_a_divide_by_4_left_behind(self):
        self.nm.LockInReferenceFrequencyScaler.value = "DivideBy4"   # a previous session
        self.nm.log.clear()
        rb = self.driver.configure(LockInSettings(settle_s=0, recording_trigger="FI3",
                                                  time_shift_us=12.5))
        writes = self._until_chunks()
        self.assertEqual(writes[:4], [("TriggerSelector", "RecordingStart"),
                                      ("TriggerMode", "On"), ("TriggerSource", "FI3"),
                                      ("TriggerActivation", "RisingEdge")])
        self.assertEqual(writes[-3:], [("LockInReferenceSourceType", "Internal"),
                                       ("LockInReferenceFrequencyScaler", "Off"),
                                       ("LockInReferenceTimeShift", 12.5)])
        self.assertEqual(rb["reference_frequency_scaler"], "Off")

    def test_scaler_not_writable_with_internal_is_a_warning(self):
        self.nm.fail_writes["LockInReferenceFrequencyScaler"] = RuntimeError("AccessException")
        with self.assertLogs("hardware.lockin_camera.heliCam_c4", "WARNING") as logs:
            self.driver.configure(LockInSettings(settle_s=0))
        self.assertTrue(any("not writable with an Internal reference" in m for m in logs.output))
        with self.assertRaises(RuntimeError):     # External: it must be written
            self.driver.configure(LockInSettings(reference_source="External", settle_s=0))

    def test_nonzero_time_shift_that_fails_is_an_error(self):
        self.nm.fail_writes["LockInReferenceTimeShift"] = RuntimeError("missing")
        with self.assertRaises(RuntimeError):
            self.driver.configure(LockInSettings(settle_s=0, time_shift_us=3.0))
        with self.assertLogs("hardware.lockin_camera.heliCam_c4", "WARNING"):
            self.driver.configure(LockInSettings(settle_s=0))

    def test_invalid_quarter_settings_refused_before_any_write(self):
        bad = LockInSettings(reference_frequency_hz=F_REF, settle_s=0).with_quarter_period(
            offset_ns=1_000)
        with self.assertRaises(ValueError):
            self.driver.configure(bad)
        self.assertEqual(self.nm.writes(), [])


# ---------------------------------------------------------------------------
# Simulator
# ---------------------------------------------------------------------------

class SimulatorTests(unittest.TestCase):

    def setUp(self):
        self.pulse = SimPulseStreamer(channel_map=CHANNELS)
        self.pulse.connect()
        self.camera = SimLockInCamera(pulse_streamer=self.pulse, channel_map=CHANNELS,
                                      shape=SHAPE)
        self.camera.connect()

    def test_divides_the_4_f_ref_reference_by_4(self):
        refmod.build_reference_loop(P, REF, quarter=QUARTER, start_channel=START).start(self.pulse)
        settings = LockInSettings(reference_frequency_hz=1e9 / P, settle_s=0,
                                  burst_frames=4).with_quarter_period()
        rb = self.camera.configure(settings)
        self.assertEqual(rb["reference_frequency_scaler"], "DivideBy4")
        self.assertAlmostEqual(self.camera._external_reference_hz(), 1e9 / P)
        self.assertEqual(self.camera.acquire_burst().i.shape, (4, *SHAPE))

    def test_recording_trigger_on_fi3_waits_for_the_start_trigger(self):
        self.pulse.start_reference_loop(1037.0, REF)          # no start trigger running
        self.camera.configure(LockInSettings(reference_source="External", settle_s=0,
                                             burst_frames=4, recording_trigger="FI3"))
        with self.assertRaises(LockInTimeout) as caught:
            self.camera.acquire_burst(timeout_s=0.05)
        self.assertIn("FI3", str(caught.exception))


# ---------------------------------------------------------------------------
# Window
# ---------------------------------------------------------------------------

class _WindowBase(unittest.TestCase):
    CHANNELS = CHANNELS

    def setUp(self):
        pulse_streamer_use.reset()
        install_wheel_guard(_APP)
        self._dir = tempfile.TemporaryDirectory()
        self.mw = SimMicrowave()
        self.mw.connect()
        self.pulse = SimPulseStreamer(channel_map=self.CHANNELS)
        self.pulse.connect()
        self.camera = SimLockInCamera(pulse_streamer=self.pulse, channel_map=self.CHANNELS,
                                      shape=SHAPE, microwave=self.mw)
        self.camera.connect()
        hardware = {"lockin_camera": self.camera, "pulse_streamer": self.pulse,
                    "microwave": self.mw, "channels": self.CHANNELS}
        self.window = LockInCameraWindow(hardware, data_directory=self._dir.name)
        w = self.window
        w.settle_spin.setValue(0)
        w.frames_spin.setValue(4)
        w.frequency_spin.setValue(F_REF)
        w.show()

    def tearDown(self):
        window = self.window
        _wait(lambda: not window.busy())
        close_confirmation.close_without_confirmation(window)
        window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        remove_wheel_guard(_APP)
        pulse_streamer_use.reset()
        self._dir.cleanup()

    def _burst(self, background=False):
        w = self.window
        started = w.take_background() if background else w.start_burst()
        self.assertTrue(started)
        self.assertTrue(_wait(lambda: not w.burst_running()))


class WindowTests(_WindowBase):

    def test_controls_tooltips_and_forced_inputs(self):
        w = self.window
        self.assertEqual(w.quarter_check.text(), QUARTER_PERIOD_LABEL)
        self.assertTrue(w.quarter_check.isEnabled())
        for widget in (w.quarter_check, w.start_divider_spin, w.start_offset_spin,
                       w.time_shift_spin, w.recording_combo):
            self.assertTrue(widget.toolTip(), widget)
        tip = w.quarter_check.toolTip()
        for words in ("4 x f_ref", "FI3", "D0", "FI2", "DivideBy4"):
            self.assertIn(words, tip)
        self.assertIn("D0", w.start_divider_spin.toolTip())
        self.assertIn("4 x f_ref", w.start_offset_spin.toolTip())
        self.assertEqual(w.start_offset_spin.suffix(), " µs")
        self.assertEqual(w.time_shift_spin.suffix(), " µs")
        self.assertEqual((w.time_shift_spin.minimum(), w.time_shift_spin.maximum()), (0.0, 489.6))
        self.assertEqual([w.recording_combo.itemText(i) for i in range(w.recording_combo.count())],
                         ["Off (start at once)", "FI2", "FI3"])
        self.assertEqual(w.quarter_section.summary(), "Off")
        w.recording_combo.setCurrentText("FI2")
        w.quarter_check.setChecked(True)
        self.assertEqual((w.reference_combo.currentText(), w.input_combo.currentText(),
                          w.recording_combo.currentText()), ("External", "FI2", "FI3"))
        for combo in (w.reference_combo, w.input_combo, w.recording_combo):
            self.assertFalse(combo.isEnabled())
            self.assertIn("quarter-period triggering", combo.toolTip())
        self.assertEqual(w.quarter_section.summary(), "On: N 8, t_off 60 µs")
        self.assertIn("P 964320 ns", w.quarter_info_label.text())
        settings = w.get_settings()
        self.assertTrue(settings.quarter_period.enabled)
        self.assertEqual(settings.scaler, "DivideBy4")
        self.assertAlmostEqual(settings.reference_frequency_hz, 1e9 / P)
        w.quarter_check.setChecked(False)
        self.assertEqual(w.recording_combo.currentText(), "FI2")      # restored
        self.assertEqual(w.reference_combo.currentText(), "Internal")
        self.assertTrue(w.recording_combo.isEnabled())

    def test_bad_offset_is_shown_and_refused(self):
        w = self.window
        w.quarter_check.setChecked(True)
        w.start_offset_spin.setValue(241.08 + 2.0)
        self.assertIn("⚠", w.quarter_info_label.text())
        with patch.object(QMessageBox, "critical") as critical:
            self.assertFalse(w.start_reference())
        self.assertIn("Quarter-period triggering", critical.call_args.args[2])
        self.assertIsNone(self.pulse.loop)

    def test_reference_runs_the_quarter_period_pattern_and_burst_records_it(self):
        w = self.window
        w.quarter_check.setChecked(True)
        w.reference_loop_button.setChecked(True)
        loop = self.pulse.loop
        self.assertEqual(loop["period_ns"], 7_714_560)
        self.assertEqual(loop["channels"], frozenset({REF, START}))
        self.assertEqual(loop["info"]["reference_signal_period_ns"], P // 4)
        self.assertIn("quarter-period", w.loop_label.text())
        self.assertIn("1037.0002", w.status_label.text())
        self.assertFalse(w.start_divider_spin.isEnabled())   # locked while it runs
        self._burst()
        rb = w.last_result["read_back"]
        self.assertEqual(rb["reference_frequency_scaler"], "DivideBy4")
        self.assertIn("DivideBy4", w.readback_labels["settings"].text())
        self.assertIn("start trigger N 8", w.readback_labels["settings"].text())
        paths = w.save_burst()
        meta = json.loads(paths[1].read_text(encoding="utf-8"))
        self.assertTrue(meta["lockin_settings"]["quarter_period"]["enabled"])
        self.assertEqual(meta["read_back"]["recording_trigger_activation"], "RisingEdge")
        self.assertEqual(meta["read_back"]["start_trigger_offset_ns"], 60_000)
        self.assertEqual(meta["reference_loop"]["mode"], "quarter-period")
        self.assertEqual(meta["reference_loop"]["loop_length_ns"], 7_714_560)
        self.assertEqual(meta["reference_loop"]["start_trigger_channel"], START)

    def test_toggling_while_the_reference_runs_restarts_it_and_stales_the_background(self):
        w = self.window
        w.reference_combo.setCurrentText("External")
        w.reference_loop_button.setChecked(True)
        self.assertEqual(self.pulse.loop["period_ns"], P)        # normal
        self._burst(background=True)
        self.assertIsNotNone(w.background)
        self.assertIsNone(w.background_problem())
        w.quarter_check.setChecked(True)
        self.assertTrue(w.reference_loop_button.isChecked())
        self.assertEqual(self.pulse.loop["period_ns"], 7_714_560)
        self.assertIn("restarted", w.status_label.text())
        self.assertIn("stale", w.status_label.text())
        self.assertIn("quarter-period triggering", w.background_problem())
        self.assertTrue(w.background_warning.isVisibleTo(w))
        w.quarter_check.setChecked(False)
        self.assertEqual(self.pulse.loop["period_ns"], P)
        self.assertEqual(self.pulse.loop["info"], {})

    def test_change_blocked_while_a_sweep_runs(self):
        w = self.window
        with patch.object(type(w), "sweep_running", return_value=True):
            w._update_controls()
            self.assertFalse(w.quarter_check.isEnabled())
            self.assertIn("sweep", w.quarter_check.toolTip())
            w.quarter_check.setChecked(True)          # programmatic: refused
            self.assertFalse(w.quarter_check.isChecked())
        w._update_controls()
        self.assertTrue(w.quarter_check.isEnabled())

    def test_wheel_needs_focus(self):
        w = self.window
        w.lockin_section.set_expanded(True)
        w.quarter_section.set_expanded(True)
        w.quarter_check.setChecked(True)
        _APP.processEvents()
        for spin in (w.start_divider_spin, w.start_offset_spin):
            before = spin.value()
            wheel(spin, steps=1)
            self.assertEqual(spin.value(), before, spin)

    def test_sweep_file_records_the_pattern(self):
        w = self.window
        w.quarter_check.setChecked(True)
        s = w.sweep
        s.settle_spin.setValue(0)
        s.points_spin.setValue(3)
        s.start_spin.setValue(2.861)
        s.stop_spin.setValue(2.881)
        self.assertTrue(s.start())
        self.assertFalse(w.quarter_check.isEnabled())
        self.assertTrue(_wait(lambda: not w.busy()))
        self.assertIsNone(self.pulse.loop)          # the sweep started and stopped it
        with h5py.File(s.saved_paths[0], "r") as f:
            meta = json.loads(f.attrs["metadata_json"])
        self.assertTrue(meta["lockin_settings"]["quarter_period"]["enabled"])
        self.assertEqual(meta["reference_loop"]["mode"], "quarter-period")
        self.assertEqual(meta["reference_loop"]["start_trigger_divider"], 8)
        self.assertEqual(meta["read_back"]["reference_frequency_scaler"], "DivideBy4")
        self.assertEqual(meta["read_back"]["recording_trigger_source"], "FI3")
        self.assertTrue(meta["mw_chop"]["quarter_period"])


class MissingChannelTests(_WindowBase):
    CHANNELS = {k: v for k, v in CHANNELS.items() if k != "lockInStartTrigger"}

    def test_mode_unavailable_and_normal_reference_works(self):
        w = self.window
        self.assertFalse(w.quarter_check.isEnabled())
        self.assertIn('"lockInStartTrigger"', w.quarter_check.toolTip())
        self.assertIn("setupInfo.json", w.quarter_check.toolTip())
        w.quarter_check.setChecked(True)            # programmatic: refused, nothing forced
        self.assertFalse(w.quarter_check.isChecked())
        self.assertEqual(w.recording_combo.currentText(), "Off (start at once)")
        self.assertIn("lockInStartTrigger", w.status_label.text())
        w.reference_combo.setCurrentText("External")
        w.reference_loop_button.setChecked(True)
        self.assertEqual(self.pulse.loop["period_ns"], P)
        self._burst()
        self.assertEqual(w.last_result["read_back"]["reference_frequency_scaler"], "Off")


if __name__ == "__main__":
    unittest.main()
