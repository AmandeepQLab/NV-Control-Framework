"""FM lock-in mode (sim): the microwave alternates between f + dev and
f - dev at f_ref, so the camera demodulates S(f + dev) - S(f - dev).

A0 pattern (period, levels, alignment with the reference, 0 V in the
background and with FM off), MW switch held on, the SG386 command sequence
and MODL 0 on finish / failure / cancel / shutdown / before the chop mode and
other measurements, the deviation limits, metadata, and the mode being
unavailable without the "fmModulation" analog channel.
"""

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import h5py
import numpy as np
from PyQt6.QtCore import QCoreApplication, QEvent
from PyQt6.QtWidgets import QApplication, QMessageBox

_APP = QApplication.instance() or QApplication(sys.argv[:1])

from framework import fm_modulation as fmmod  # noqa: E402
from framework import lockin_background as bgmod  # noqa: E402
from framework import lockin_reference as refmod  # noqa: E402
from framework import microwave_safety  # noqa: E402
from framework import mw_chop as chop  # noqa: E402
from framework import pulse_streamer_use  # noqa: E402
from gui import close_confirmation  # noqa: E402
from gui import lockin_camera_window as lcw  # noqa: E402
from gui.lockin_camera_window import LockInCameraWindow  # noqa: E402
from hardware.lockin_camera.settings import LockInSettings, QuarterPeriodSettings  # noqa: E402
from hardware.lockin_camera.sim_lockin_camera import (  # noqa: E402
    SIM_NV_F0_HZ,
    SimLockInCamera,
)
from hardware.microwave.sg386 import SG386  # noqa: E402
from hardware.microwave.sim_microwave import SimMicrowave  # noqa: E402
from hardware.pulse_streamer import swabian_pulse_streamer as sps  # noqa: E402
from hardware.pulse_streamer.loop_sequence import compile_analog_loop  # noqa: E402
from hardware.pulse_streamer.sim_pulse_streamer import SimPulseStreamer  # noqa: E402

REF, START, MW, LASER, A0 = 4, 0, 2, 1, 0
CHANNELS = {"lockInReference": REF, "lockInStartTrigger": START, "MW": MW,
            "greenLaser": LASER, "flipMF_X": 6}
ANALOG = {"fmModulation": A0, "aomPower": 1}
SHAPE = (24, 20)
P = 964_320          # 1037.0002 Hz (a multiple of 4 ns)
FM_SEQUENCE = ["TYPE 1", "MFNC 5", "COUP 1", "FDEV 8.061e+06", "MODL 1"]


def _wait(predicate, timeout_s=20.0):
    end = time.monotonic() + timeout_s
    while not predicate() and time.monotonic() < end:
        _APP.processEvents()
        time.sleep(0.002)
    _APP.processEvents()
    return predicate()


def _fm_settings(**kw):
    values = dict(enabled=True, frequency_hz=2.8714e9, power_dbm=-10.0, phase_deg=0,
                  mode=chop.MODE_FM)
    values.update(kw)
    return chop.MwChopSettings(**values)


# ---------------------------------------------------------------------------
# pattern
# ---------------------------------------------------------------------------


class PatternTests(unittest.TestCase):

    def test_normal_mode_a0_square_wave_and_mw_held_on(self):
        loop = refmod.build_reference_loop(P, REF, mw_channel=MW, laser_channel=LASER,
                                           fm_channel=A0, fm_volts=0.8)
        self.assertEqual(loop.length_ns, P)
        self.assertEqual(loop.windows[REF], [(0, P // 2)])
        self.assertEqual(loop.windows[MW], [(0, P)])          # MW on all the time
        self.assertEqual(loop.windows[LASER], [(0, P)])
        # +V in the first half (the reference's high half), -V in the second:
        # edges at 0 and P/2, as the MW switch's in chop mode.
        self.assertEqual(loop.analog, {A0: [(0, P // 2, 0.8), (P // 2, P // 2, -0.8)]})
        compiled = compile_analog_loop(loop.length_ns, loop.analog)
        self.assertEqual(compiled[A0], [(P // 2, 0.8), (P // 2, -0.8)])
        self.assertEqual(sum(d for d, _v in compiled[A0]), P)

    def test_phase_180_inverts_a0(self):
        loop = refmod.build_reference_loop(P, REF, mw_channel=MW, fm_channel=A0,
                                           fm_volts=1.0, phase_deg=180)
        self.assertEqual(loop.analog[A0], [(0, P // 2, -1.0), (P // 2, P // 2, 1.0)])

    def test_background_a0_at_zero_mw_still_on(self):
        loop = refmod.build_reference_loop(P, REF, mw_channel=MW, laser_channel=LASER,
                                           fm_channel=A0, fm_volts=1.0, mw_on=False)
        self.assertEqual(loop.analog, {})
        self.assertEqual(loop.windows[MW], [(0, P)])
        self.assertEqual(loop.record()["fm_driven"], False)

    def test_quarter_period_a0_on_reference_rising_edges(self):
        quarter = QuarterPeriodSettings(enabled=True, divider=8, offset_ns=60_000)
        loop = refmod.build_reference_loop(P, REF, quarter=quarter, start_channel=START,
                                           mw_channel=MW, laser_channel=LASER,
                                           fm_channel=A0, fm_volts=1.0)
        self.assertEqual(loop.length_ns, 8 * P)
        self.assertEqual(loop.windows[MW], [(0, 8 * P)])
        windows = loop.analog[A0]
        self.assertEqual(len(windows), 16)
        rising = {start for start, _d in loop.windows[REF]}
        for j in range(8):
            self.assertEqual(windows[2 * j], (j * P, P // 2, 1.0))
            self.assertEqual(windows[2 * j + 1], (j * P + P // 2, P // 2, -1.0))
        for start, _d, _v in windows:
            self.assertIn(start, rising)                   # every A0 step on a rising edge
        # Start trigger as without FM.
        self.assertEqual(loop.windows[START], [(60_000, 4 * P)])
        self.assertEqual(sum(d for d, _ in compile_analog_loop(8 * P, loop.analog)[A0]), 8 * P)

    def test_fm_off_leaves_a0_undriven(self):
        loop = refmod.build_reference_loop(P, REF, mw_channel=MW, laser_channel=LASER)
        self.assertEqual(loop.analog, {})
        self.assertIsNone(loop.fm_channel)
        calls = []

        class Pulse:
            def start_loop(self, *args, **kwargs):
                calls.append((args, kwargs))
        loop.start(Pulse())
        self.assertEqual(calls, [((P, loop.windows), {})])   # as before FM existed

    def test_analog_level_outside_one_volt_refused(self):
        with self.assertRaises(ValueError):
            compile_analog_loop(P, {A0: [(0, P // 2, 1.2)]})


class PulseStreamerTests(unittest.TestCase):

    def test_sim_loop_keeps_analog_through_relay_restream_and_stops_at_zero(self):
        pulse = SimPulseStreamer(channel_map=CHANNELS)
        pulse.connect()
        analog = {A0: [(0, P // 2, 1.0), (P // 2, P // 2, -1.0)]}
        pulse.start_loop(P, {REF: [(0, P // 2)], MW: [(0, P)]}, analog=analog)
        self.assertEqual(pulse.analog_patterns, {A0: [(P // 2, 1.0), (P // 2, -1.0)]})
        pulse.set_digital_output(6, True)
        pulse.sync_outputs()
        self.assertEqual(pulse.analog_patterns, {A0: [(P // 2, 1.0), (P // 2, -1.0)]})
        pulse.stop_loop()
        self.assertEqual(pulse.analog_patterns, {})

    def test_swabian_driver_streams_analog_channel(self):
        calls = []

        class Seq:
            def setDigital(self, ch, pattern):
                calls.append(("digital", ch, pattern))

            def setAnalog(self, ch, pattern):
                calls.append(("analog", ch, pattern))

        class PS:
            def createSequence(self):
                return Seq()

            def stream(self, seq, n_runs=None, final=None):
                calls.append(("stream", n_runs))

            def constant(self, state):
                calls.append(("constant", state))

        driver = sps.SwabianPulseStreamer("0.0.0.0", channel_map=CHANNELS)
        driver.ps = PS()
        with patch.object(sps, "OutputState", lambda digi, A0=0.0, A1=0.0: ("state", digi, A0, A1)):
            driver.start_loop(P, {REF: [(0, P // 2)], MW: [(0, P)]},
                              analog={A0: [(0, P // 2, 0.5), (P // 2, P // 2, -0.5)]})
            self.assertIn(("analog", A0, [(P // 2, 0.5), (P // 2, -0.5)]), calls)
            self.assertEqual(driver.loop["analog"], {A0: [(0, P // 2, 0.5), (P // 2, P // 2, -0.5)]})
            driver.stop_loop()
        # Idle: analog outputs at 0 V (OutputState default).
        self.assertEqual(calls[-1], ("constant", ("state", [], 0.0, 0.0)))

    def test_swabian_without_analog_sends_no_analog(self):
        calls = []

        class Seq:
            def setDigital(self, ch, pattern):
                calls.append("digital")

            def setAnalog(self, ch, pattern):
                calls.append("analog")

        class PS:
            def createSequence(self):
                return Seq()

            def stream(self, *a, **k):
                pass

        driver = sps.SwabianPulseStreamer("0.0.0.0", channel_map=CHANNELS)
        driver.ps = PS()
        with patch.object(sps, "OutputState", lambda digi, A0=0.0, A1=0.0: None):
            driver.start_loop(P, {REF: [(0, P // 2)]})
        self.assertNotIn("analog", calls)


# ---------------------------------------------------------------------------
# SG386
# ---------------------------------------------------------------------------


class FakeInstrument:
    def __init__(self):
        self.writes = []
        self.answers = {"MODL?": "1", "TYPE?": "1", "MFNC?": "5", "FDEV?": "8061000.0",
                        "COUP?": "1"}

    def write(self, text):
        self.writes.append(text)

    def query(self, text):
        return self.answers[text]


class SG386CommandTests(unittest.TestCase):

    def setUp(self):
        with patch("pyvisa.ResourceManager"):
            self.sg = SG386("0.0.0.0")
        self.sg.inst = FakeInstrument()

    def test_configure_fm_order(self):
        fmmod.configure_fm(self.sg, 8.061e6)
        self.assertEqual(self.sg.inst.writes,
                         ["TYPE 1", "MFNC 5", "COUP 1", "FDEV 8061000.0 Hz", "MODL 1"])

    def test_modulation_off_and_read_back(self):
        self.sg.modulation_off()
        self.assertEqual(self.sg.inst.writes, ["MODL 0"])
        values = fmmod.read_modulation(self.sg)
        self.assertEqual(values, {"MODL": 1, "TYPE": 1, "MFNC": 5, "FDEV": 8.061e6, "COUP": 1,
                                  "source": "read back"})
        self.assertEqual(fmmod.read_back_text(values),
                         "MODL 1, TYPE FM, MFNC external, FDEV 8.061 MHz, COUP DC (read back)")
        self.assertIsNone(fmmod.fm_read_back_problem(values, 8.061e6))
        self.assertIn("FDEV", fmmod.fm_read_back_problem(values, 4e6))


class LimitTests(unittest.TestCase):

    def test_sg386_table(self):
        table = [(50e6, 46e6), (93.75e6, 2.25e6), (100e6, 1e6), (189.84375e6, 1e6),
                 (300e6, 2e6), (500e6, 4e6), (1.0e9, 8e6), (1.51875e9, 8e6),
                 (1.6e9, 16e6), (2.87e9, 16e6), (3.0375e9, 16e6), (3.1e9, 32e6),
                 (6.075e9, 32e6), (7e9, 64e6)]
        for carrier, limit in table:
            self.assertEqual(fmmod.max_fm_deviation_hz(carrier), limit, carrier)
        self.assertEqual(fmmod.max_fm_deviation_hz(1e6), 1e6)   # smaller of fc and 96 MHz - fc

    def test_fdev_scales_with_v_fm(self):
        self.assertAlmostEqual(fmmod.fdev_setting_hz(8.061e6, 1.0), 8.061e6)
        self.assertAlmostEqual(fmmod.fdev_setting_hz(4e6, 0.5), 8e6)

    def test_problems(self):
        self.assertIsNone(fmmod.fm_problem(8.061e6, 1.0, [2.87e9]))
        self.assertIsNone(fmmod.fm_problem(16e6, 1.0, [2.87e9]))
        self.assertIn("16 MHz", fmmod.fm_problem(16.1e6, 1.0, [2.87e9]))
        # 8.061 MHz at 0.5 V needs FDEV 16.122 MHz.
        self.assertIn("FDEV 16.122 MHz", fmmod.fm_problem(8.061e6, 0.5, [2.87e9]))
        self.assertIsNone(fmmod.fm_problem(20e6, 1.0, [3.1e9]))
        self.assertIn("16 MHz", fmmod.fm_problem(20e6, 1.0, [3.1e9, 2.9e9]))
        self.assertIn("V_fm", fmmod.fm_problem(8e6, 0.0, [2.87e9]))
        self.assertIn("V_fm", fmmod.fm_problem(8e6, 1.2, [2.87e9]))
        self.assertIn("V_fm", chop.settings_problem(_fm_settings(fm_amplitude_v=0.0)))
        self.assertIn("16 MHz", chop.settings_problem(_fm_settings(fm_deviation_hz=17e6)))
        self.assertIsNone(chop.settings_problem(_fm_settings()))


# ---------------------------------------------------------------------------
# MwChop in FM mode
# ---------------------------------------------------------------------------


class MwChopFmTests(unittest.TestCase):

    def setUp(self):
        self.mw = SimMicrowave()
        self.mw.connect()
        self.pulse = SimPulseStreamer(channel_map=CHANNELS)
        self.pulse.connect()

    def make(self, settings=None, analog=ANALOG):
        return chop.MwChop(self.mw, self.pulse, CHANNELS, settings or _fm_settings(),
                           analog_channel_map=analog)

    def test_start_configures_fm_then_rf_and_pattern(self):
        c = self.make()
        c.start(1037.0)
        self.assertEqual(self.mw.modulation_commands, FM_SEQUENCE)
        self.assertTrue(self.mw.rf_enabled)
        self.assertEqual(self.mw.frequency, 2.8714e9)
        self.assertEqual(self.pulse.loop["windows"][MW], [(0, P)])
        self.assertEqual(self.pulse.analog_patterns[A0], [(P // 2, 1.0), (P // 2, -1.0)])
        record = c.record()
        self.assertEqual(record["mode"], chop.MODE_FM)
        self.assertEqual(record["gate"], chop.FM_MODULATING)
        self.assertEqual(record["fm_deviation_hz"], 8.061e6)
        self.assertEqual(record["fm_amplitude_v"], 1.0)
        self.assertEqual(record["fm_fdev_setting_hz"], 8.061e6)
        self.assertEqual(record["sg386_modulation"]["MODL"], 1)
        self.assertEqual(record["sg386_modulation"]["source"], "read back")
        text = chop.record_text(record)
        self.assertIn("MW FM on: 2.871400 GHz (read back)", text)
        self.assertIn("MODL 1, TYPE FM, MFNC external, FDEV 8.061 MHz, COUP DC (read back)", text)

    def test_fdev_for_smaller_v_fm(self):
        c = self.make(_fm_settings(fm_deviation_hz=4e6, fm_amplitude_v=0.5))
        c.start(1037.0)
        self.assertIn("FDEV 8e+06", self.mw.modulation_commands)
        self.assertEqual(self.pulse.analog_patterns[A0], [(P // 2, 0.5), (P // 2, -0.5)])

    def test_stop_sends_modl_0(self):
        c = self.make()
        c.start(1037.0)
        self.assertEqual(c.stop(), [])
        self.assertEqual(self.mw.modulation_commands[-1], "MODL 0")
        self.assertFalse(self.mw.rf_enabled)
        self.assertIsNone(self.pulse.loop)

    def test_failed_start_sends_modl_0(self):
        c = self.make()
        with patch.object(self.pulse, "start_loop", side_effect=RuntimeError("stream failed")):
            with self.assertRaises(RuntimeError):
                c.start(1037.0)
        self.assertEqual(self.mw.modulation_commands[-1], "MODL 0")
        self.assertFalse(self.mw.rf_enabled)

    def test_replaced_loop_sends_modl_0(self):
        c = self.make()
        c.start(1037.0)
        c.abandon_rf_off()
        self.assertEqual(self.mw.modulation_commands[-1], "MODL 0")

    def test_background_holds_a0_at_zero_mw_on(self):
        c = self.make()
        c.start(1037.0)
        c.gate_off()
        self.assertEqual(self.pulse.analog_patterns, {})
        self.assertEqual(self.pulse.loop["windows"][MW], [(0, P)])
        self.assertEqual(c.record()["gate"], chop.FM_HELD)
        self.assertIn("A0 0 V (background)", chop.record_text(c.record()))
        c.gate_on()
        self.assertEqual(self.pulse.analog_patterns[A0], [(P // 2, 1.0), (P // 2, -1.0)])

    def test_chop_mode_sends_modl_0_first(self):
        fm = self.make()
        fm.start(1037.0)
        fm.stop()
        self.mw.modulation = dict(self.mw.modulation, MODL=1)   # left on somehow
        self.mw.modulation_commands.clear()
        c = self.make(_fm_settings(mode=chop.MODE_CHOP))
        c.start(1037.0)
        self.assertEqual(self.mw.modulation_commands, ["MODL 0"])
        self.assertEqual(c.record()["sg386_modulation"]["MODL"], 0)
        self.assertEqual(self.pulse.analog_patterns, {})

    def test_unavailable_without_analog_channel(self):
        reason = chop.fm_unavailable_reason(self.mw, {"aomPower": 1})
        self.assertIn('"fmModulation"', reason)
        self.assertIn("analogchannelNames", reason)
        c = self.make(analog={})
        with self.assertRaises(RuntimeError):
            c.start(1037.0)
        self.assertEqual(self.mw.modulation_commands, [])      # nothing sent
        self.assertIsNone(self.pulse.loop)


class SimCameraFmTests(unittest.TestCase):

    def test_dispersive_response(self):
        mw = SimMicrowave()
        mw.connect()
        pulse = SimPulseStreamer(channel_map=CHANNELS)
        pulse.connect()
        cam = SimLockInCamera(pulse_streamer=pulse, channel_map=CHANNELS, shape=SHAPE,
                              microwave=mw, noise_counts=0, fixed_pattern_counts=0,
                              dead_pixels=0)
        cam.connect()
        settings = LockInSettings(reference_source="External", burst_frames=4)
        c = chop.MwChop(mw, pulse, CHANNELS, _fm_settings(fm_deviation_hz=3e6),
                        analog_channel_map=ANALOG)
        c.start(1037.0)
        cam.configure(settings)

        def signal(f):
            mw.set_frequency(f)
            burst = cam.acquire_burst()
            return float(burst.i.astype(float).mean() - 512)

        below, centre, above = (signal(SIM_NV_F0_HZ - 3e6), signal(SIM_NV_F0_HZ),
                                signal(SIM_NV_F0_HZ + 3e6))
        self.assertLess(abs(centre), 0.5)
        self.assertGreater(abs(below), 2.0)
        self.assertAlmostEqual(below, -above, delta=0.5)
        c.gate_off()                                  # A0 at 0 V: no signal
        self.assertLess(abs(signal(SIM_NV_F0_HZ - 3e6)), 0.5)


# ---------------------------------------------------------------------------
# other measurements, startup and shutdown
# ---------------------------------------------------------------------------


class OtherMeasurementTests(unittest.TestCase):

    def test_zero_field_start_sends_modl_0(self):
        mw = SimMicrowave()
        mw.modulation["MODL"] = 1
        record = microwave_safety.ensure_rf_off(mw)
        self.assertEqual(mw.modulation_commands, ["MODL 0"])
        self.assertTrue(record["sg386_modulation_off_commanded"])

    def test_odmr_first_point_sends_modl_0_once(self):
        from experiments.odmr_experiment import ODMRExperiment
        mw = SimMicrowave()
        mw.modulation["MODL"] = 1
        exp = ODMRExperiment.__new__(ODMRExperiment)
        exp.hw = {"microwave": mw}
        exp.config = {"mw_power_dbm": -10, "mw_settle_s": 0.0}
        exp._timing = None
        exp._record_timing = lambda *a, **k: None
        exp.set_scan_point(2.87e9)
        exp.set_scan_point(2.88e9)
        self.assertEqual(mw.modulation_commands, ["MODL 0"])
        self.assertEqual(mw.modulation["MODL"], 0)
        self.assertTrue(mw.rf_enabled)

    def test_hardware_manager_analog_map_and_modl_0_at_startup_and_shutdown(self):
        from tests.test_lockin_camera_hardware_manager import _initialized, config_with_lockin
        config = config_with_lockin()     # an in-memory copy; the file is not written
        pg = config.config["pulseGenerator"]
        pg["analogchannelNames"] = ["aomPower", "fmModulation"]
        pg["analogchannelValues"] = [1, 0]
        manager = _initialized(config)
        try:
            mw = manager.hardware["microwave"]
            self.assertIn("MODL 0", mw.modulation_commands)            # startup
            self.assertEqual(manager.hardware["analog_channels"],
                             {"aomPower": 1, "fmModulation": 0})
            mw.modulation_commands.clear()
        finally:
            manager.shutdown()
        self.assertEqual(mw.modulation_commands, ["MODL 0"])          # shutdown


# ---------------------------------------------------------------------------
# window
# ---------------------------------------------------------------------------


class _WindowCase(unittest.TestCase):
    analog = ANALOG

    def setUp(self):
        pulse_streamer_use.reset()
        self._dir = tempfile.TemporaryDirectory()
        self.mw = SimMicrowave()
        self.mw.connect()
        self.pulse = SimPulseStreamer(channel_map=CHANNELS)
        self.pulse.connect()
        self.camera = SimLockInCamera(pulse_streamer=self.pulse, channel_map=CHANNELS,
                                      shape=SHAPE, microwave=self.mw)
        self.camera.connect()
        self.contexts = []
        configure = self.camera.configure

        def recording_configure(settings, context=None):
            self.contexts.append(context)
            return configure(settings, context=context)
        self.camera.configure = recording_configure
        hardware = {"lockin_camera": self.camera, "pulse_streamer": self.pulse,
                    "microwave": self.mw, "channels": CHANNELS,
                    "analog_channels": dict(self.analog)}
        self.window = LockInCameraWindow(hardware, data_directory=self._dir.name)
        w = self.window
        w.loop_sleep = lambda s: None
        w.settle_spin.setValue(0)
        w.frames_spin.setValue(4)
        w.timeout_spin.setValue(2.0)
        w.reference_combo.setCurrentText("External")
        s = w.sweep
        s.settle_spin.setValue(0)
        s.points_spin.setValue(5)
        s.start_spin.setValue(2.861)
        s.stop_spin.setValue(2.881)
        w.show()

    def tearDown(self):
        window = self.window
        _wait(lambda: not window.busy())
        close_confirmation.close_without_confirmation(window)
        window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        pulse_streamer_use.reset()
        self._dir.cleanup()

    def _done(self):
        self.assertTrue(_wait(lambda: not self.window.busy()))

    def select_fm(self):
        w = self.window
        w.mw_chop_check.setChecked(True)
        w.set_mw_mode(chop.MODE_FM)
        self.assertEqual(w.mw_mode(), chop.MODE_FM)


class WindowFmUnavailableTests(_WindowCase):
    analog = {"aomPower": 1}

    def test_fm_item_disabled_with_entry_named(self):
        w = self.window
        item = w.mw_mode_combo.model().item(chop.MODES.index(chop.MODE_FM))
        self.assertFalse(item.isEnabled())
        self.assertIn('"fmModulation"', item.toolTip())
        self.assertIn("analogchannelNames", w.mw_mode_combo.toolTip())
        w.set_mw_mode(chop.MODE_FM)
        w._update_controls()
        self.assertEqual(w.mw_mode(), chop.MODE_CHOP)
        # The chop mode still works.
        w.mw_chop_check.setChecked(True)
        self.assertTrue(w.start_reference())
        self.assertEqual(self.mw.modulation_commands, ["MODL 0"])
        w.stop_reference()


class WindowFmTests(_WindowCase):

    def test_controls_and_tooltips(self):
        w = self.window
        self.assertEqual(w.mw_chop_section.title(), "MW modulation")
        self.assertEqual([w.mw_mode_combo.itemText(i) for i in range(2)],
                         ["MW on/off chop", "FM between two slopes"])
        tip = w.mw_mode_combo.toolTip()
        for text in ("MOD IN", "S(f + deviation) - S(f - deviation)", "zero at the line centre",
                     "MODL 0"):
            self.assertIn(text, tip)
        self.assertIn("scope", w.fm_amplitude_spin.toolTip())
        self.assertEqual(w.fm_deviation_spin.suffix(), " MHz")
        self.assertEqual(w.fm_amplitude_spin.suffix(), " V")
        self.assertEqual(w.fm_deviation_spin.value(), 8.061)
        self.assertEqual(w.fm_amplitude_spin.value(), 1.0)
        self.assertEqual((w.fm_amplitude_spin.minimum(), w.fm_amplitude_spin.maximum()), (0, 1))
        self.assertTrue(w.fm_deviation_spin.isHidden())
        self.select_fm()
        self.assertFalse(w.fm_deviation_spin.isHidden())
        self.assertIn("FM ±8.061 MHz (A0 ±1 V)", w.mw_chop_section.summary())

    def test_manual_reference_in_fm_and_indicator(self):
        w = self.window
        self.select_fm()
        self.assertTrue(w.start_reference())
        self.assertEqual(self.mw.modulation_commands, FM_SEQUENCE)
        self.assertEqual(self.pulse.loop["windows"][MW], [(0, P)])
        self.assertIn(A0, self.pulse.analog_patterns)
        self.assertIn("MW FM ±8.061 MHz (A0 ±1 V) on", w.reference_state_label.text())
        for widget in (w.mw_mode_combo, w.fm_deviation_spin, w.fm_amplitude_spin):
            self.assertFalse(widget.isEnabled())
        w.stop_reference()
        self.assertEqual(self.mw.modulation_commands[-1], "MODL 0")
        self.assertEqual(self.pulse.analog_patterns, {})
        self.assertEqual(w.reference_state_label.text(), "Reference: off")

    def test_deviation_over_limit_refused_before_sending(self):
        w = self.window
        self.select_fm()
        w.fm_amplitude_spin.setValue(0.5)          # FDEV 16.122 MHz > 16 MHz at 2.87 GHz
        with patch.object(QMessageBox, "critical") as box:
            self.assertFalse(w.start_reference())
        self.assertIn("16 MHz", box.call_args[0][2])
        self.assertEqual(self.mw.modulation_commands, [])
        self.assertIsNone(self.pulse.loop)

    def test_test_burst_fm_then_modl_0_and_metadata(self):
        w = self.window
        self.select_fm()
        self.assertTrue(w.start_burst())
        self._done()
        self.assertIsNone(self.pulse.loop)
        self.assertEqual(self.mw.modulation_commands, FM_SEQUENCE + ["MODL 0"])
        self.assertFalse(self.mw.rf_enabled)
        self.assertIn("MODL 1, TYPE FM, MFNC external, FDEV 8.061 MHz, COUP DC (read back)",
                      self.contexts[-1])
        record = w.last_result["mw_chop"]
        self.assertEqual(record["mode"], chop.MODE_FM)
        w.save_frames_check.setChecked(False)
        paths = w.save_burst()
        saved = json.loads(Path(paths[1]).read_text(encoding="utf-8"))
        self.assertEqual(saved["modulation"]["mode"], "fm")
        self.assertEqual(saved["modulation"]["fm_deviation_hz"], 8.061e6)
        self.assertEqual(saved["modulation"]["fm_amplitude_v"], 1.0)
        self.assertEqual(saved["modulation"]["sg386_modulation"]["MODL"], 1)
        self.assertEqual(saved["mw_chop"]["sg386_modulation"]["FDEV"], 8.061e6)
        self.assertEqual(saved["reference_loop"]["modulation"], "fm")

    def test_failed_burst_sends_modl_0(self):
        w = self.window
        self.select_fm()
        with patch.object(self.camera, "acquire_burst", side_effect=RuntimeError("boom")):
            self.assertTrue(w.start_burst())
            self._done()
        self.assertIsNone(self.pulse.loop)
        self.assertEqual(self.mw.modulation_commands[-1], "MODL 0")

    def test_background_a0_zero_and_method(self):
        w = self.window
        self.select_fm()
        seen = []
        acquire = self.camera.acquire_burst

        def watching(timeout_s=None):
            seen.append((dict(self.pulse.analog_patterns),
                         self.pulse.loop["windows"].get(MW)))
            return acquire(timeout_s)
        self.camera.acquire_burst = watching
        self.assertTrue(w.take_background())
        self._done()
        self.assertEqual(seen, [({}, [(0, P)])])       # A0 at 0 V, MW on
        self.assertEqual(w.background.method, bgmod.METHOD_FM_OFF)
        self.assertEqual(w.background.mw_chop["mode"], "fm")
        self.assertIn("FM off for it", w.background_label.text())
        self.assertEqual(self.mw.modulation_commands[-1], "MODL 0")
        # Valid for FM bursts, stale for the chop mode.
        self.assertIsNone(w.background_problem())
        w.set_mw_mode(chop.MODE_CHOP)
        self.assertIn("MW modulation (chop / FM)", w.background_problem())

    def test_sweep_in_fm_saves_mode_and_modl_0(self):
        w = self.window
        self.select_fm()
        s = w.sweep
        self.assertTrue(s.start())
        self.assertTrue(_wait(lambda: not s.running(), 60))
        self._done()
        self.assertIsNone(self.pulse.loop)
        self.assertEqual(self.mw.modulation_commands[:5], FM_SEQUENCE)
        self.assertEqual(self.mw.modulation_commands[-1], "MODL 0")
        h5 = s.saved_paths[0]
        with h5py.File(h5, "r") as f:
            self.assertEqual(f.attrs["modulation_mode"], "fm")
            self.assertEqual(f.attrs["fm_deviation_hz"], 8.061e6)
            self.assertEqual(f.attrs["fm_amplitude_v"], 1.0)
            meta = json.loads(f.attrs["metadata_json"])
        self.assertEqual(meta["modulation"]["mode"], "fm")
        self.assertEqual(meta["modulation"]["sg386_modulation"]["MFNC"], 5)
        self.assertEqual(meta["backgrounds"][0]["method"], bgmod.METHOD_FM_OFF)
        self.assertTrue(np.isfinite(meta["theta_deg"]))

    def test_cancelled_sweep_sends_modl_0(self):
        w = self.window
        self.select_fm()
        s = w.sweep
        s.points_spin.setValue(41)
        s.settle_spin.setValue(50)              # slow enough to stop it mid-run
        s.sleep = time.sleep
        self.assertTrue(s.start())
        self.assertTrue(_wait(lambda: s.data is not None and s.data.measured().sum() >= 1, 30))
        s.toggle()
        self.assertTrue(_wait(lambda: not s.running(), 30))
        self._done()
        self.assertTrue(s.summary["stopped"])
        self.assertEqual(self.mw.modulation_commands[-1], "MODL 0")
        self.assertIsNone(self.pulse.loop)

    def test_sweep_refused_when_fdev_exceeds_limit_somewhere(self):
        w = self.window
        self.select_fm()
        w.fm_deviation_spin.setValue(20.0)
        s = w.sweep
        s.start_spin.setValue(3.0)
        s.stop_spin.setValue(3.1)                       # 3.0 GHz: limit 16 MHz
        with patch.object(QMessageBox, "critical") as box:
            self.assertFalse(s.start())
        self.assertIn("16 MHz", box.call_args[0][2])
        self.assertEqual(self.mw.modulation_commands, [])

    def test_manual_fm_reference_survives_sweep(self):
        w = self.window
        self.select_fm()
        self.assertTrue(w.start_reference())
        s = w.sweep
        self.assertTrue(s.start())
        self.assertTrue(_wait(lambda: not s.running(), 60))
        self._done()
        # The user's FM reference is left running (MODL still 1), carrier back.
        self.assertIsNotNone(self.pulse.loop)
        self.assertEqual(self.mw.modulation["MODL"], 1)
        self.assertEqual(self.mw.frequency, w.mw_chop.settings.frequency_hz)
        w.stop_reference()
        self.assertEqual(self.mw.modulation["MODL"], 0)


if __name__ == "__main__":
    unittest.main()
