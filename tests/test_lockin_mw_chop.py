"""MW chop in the Lock-in Camera window (framework/mw_chop.py).

The pattern (reference square wave, MW switch in phase or 180° shifted,
laser gate held on, relays held), the phase, start/stop restoring the
SG386 and Pulse Streamer state, the locks against ODMR and experiments,
the background with the MW switch held off, and the metadata (burst,
background, console configure line, saved JSON). All on the simulators.
"""

import json
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from PyQt6.QtCore import QCoreApplication, QEvent
from PyQt6.QtWidgets import QApplication, QMessageBox

_APP = QApplication.instance() or QApplication(sys.argv[:1])

from framework import lockin_background as bgmod  # noqa: E402
from framework import mw_chop as chop  # noqa: E402
from framework import pulse_streamer_use  # noqa: E402
from gui import close_confirmation  # noqa: E402
from gui.lockin_camera_window import LockInCameraWindow  # noqa: E402
from hardware.lockin_camera.sim_lockin_camera import SimLockInCamera  # noqa: E402
from hardware.microwave.sim_microwave import SimMicrowave  # noqa: E402
from hardware.pulse_streamer.loop_sequence import compile_loop, reference_period_ns  # noqa: E402
from hardware.pulse_streamer.sim_pulse_streamer import SimPulseStreamer  # noqa: E402

CHANNELS = {"greenLaser": 1, "MW": 2, "flipMF_X": 6, "lockInReference": 4}
REF, MW, LASER, RELAY = 4, 2, 1, 6
SHAPE = (24, 20)
PERIOD = reference_period_ns(1037.0)   # 964320 ns


def _wait(predicate, timeout_s=10.0):
    end = time.monotonic() + timeout_s
    while not predicate() and time.monotonic() < end:
        _APP.processEvents()
        time.sleep(0.005)
    _APP.processEvents()
    return predicate()


def _levels(pattern):
    """Expand [(duration, level)] to the level at each ns boundary of the
    halves (cheap check: level at a list of sample times)."""
    def level_at(t):
        cursor = 0
        for duration, level in pattern:
            if cursor <= t < cursor + duration:
                return level
            cursor += duration
        raise AssertionError(f"t={t} outside the pattern")
    return level_at


class PatternTests(unittest.TestCase):

    def _compiled(self, period, phase, mw_on=True, persistent=None):
        persistent = persistent or {1: False, 2: False, 4: False, 6: True}
        windows = chop.chop_windows(period, REF, MW, LASER, phase, mw_on=mw_on)
        return compile_loop(period, windows, persistent)

    def test_phase_0_mw_follows_the_reference_laser_on_relay_held(self):
        compiled = self._compiled(PERIOD, 0)
        half = PERIOD // 2
        self.assertEqual(compiled[REF], [(half, 1), (PERIOD - half, 0)])
        self.assertEqual(compiled[MW], compiled[REF])
        self.assertEqual(compiled[LASER], [(PERIOD, 1)])
        self.assertEqual(compiled[RELAY], [(PERIOD, 1)])
        for pattern in compiled.values():
            self.assertEqual(sum(d for d, _ in pattern), PERIOD)

    def test_phase_180_mw_is_the_complement_of_the_reference(self):
        for period in (PERIOD, PERIOD + 1):     # even and odd periods
            compiled = self._compiled(period, 180)
            ref, mw = _levels(compiled[REF]), _levels(compiled[MW])
            for t in (0, 1, period // 2 - 1, period // 2, period // 2 + 1, period - 1):
                self.assertEqual(ref(t) + mw(t), 1, f"period {period}, t {t}")
            self.assertEqual(sum(d for d, _ in compiled[MW]), period)
        self.assertEqual(chop.mw_windows(10, 180), [(5, 5)])
        self.assertEqual(chop.mw_windows(11, 180), [(5, 6)])

    def test_mw_off_holds_the_switch_low_reference_and_laser_unchanged(self):
        on = self._compiled(PERIOD, 0)
        off = self._compiled(PERIOD, 0, mw_on=False)
        self.assertEqual(off[MW], [(PERIOD, 0)])
        self.assertEqual(off[REF], on[REF])
        self.assertEqual(off[LASER], on[LASER])

    def test_invalid_patterns_and_settings_are_refused(self):
        with self.assertRaises(ValueError):
            chop.chop_windows(PERIOD, REF, REF, LASER, 0)
        with self.assertRaises(ValueError):
            chop.chop_windows(PERIOD, REF, MW, LASER, 90)
        with self.assertRaises(ValueError):
            chop.chop_windows(PERIOD, REF, None, LASER, 0)
        ok = chop.MwChopSettings(enabled=True)
        self.assertIsNone(chop.settings_problem(ok))
        self.assertIn("outside", chop.settings_problem(
            chop.MwChopSettings(frequency_hz=7e9)))
        self.assertIn("outside", chop.settings_problem(chop.MwChopSettings(power_dbm=30)))
        self.assertIn("phase", chop.settings_problem(chop.MwChopSettings(phase_deg=90)))

    def test_channels_come_from_the_channel_map(self):
        self.assertEqual(chop.channels_from(CHANNELS), (4, 2, 1))
        self.assertIn("'MW'", chop.unavailable_reason(
            SimMicrowave(), SimPulseStreamer(), {"lockInReference": 4}))
        self.assertIn("SG386", chop.unavailable_reason(None, SimPulseStreamer(), CHANNELS))


class MwChopTests(unittest.TestCase):

    def setUp(self):
        self.mw = SimMicrowave()
        self.mw.connect()
        self.pulse = SimPulseStreamer(channel_map=CHANNELS)
        self.pulse.connect()
        self.pulse.set_digital_output(RELAY, True)
        self.settings = chop.MwChopSettings(enabled=True, frequency_hz=2.8705e9,
                                            power_dbm=-12.0, phase_deg=180)

    def test_start_sets_the_sg386_and_the_pattern_stop_restores_idle(self):
        c = chop.MwChop(self.mw, self.pulse, CHANNELS, self.settings)
        actual = c.start(1037.0)
        self.assertAlmostEqual(actual, 1e9 / PERIOD)
        self.assertEqual(self.mw.frequency, 2.8705e9)
        self.assertEqual(self.mw.power, -12.0)
        self.assertTrue(self.mw.is_rf_on())
        self.assertEqual(self.pulse.loop["channels"], frozenset({REF, MW, LASER}))
        self.assertEqual(self.pulse.loop_patterns[MW][0], (PERIOD // 2, 0))   # 180°
        self.assertEqual(self.pulse.loop_patterns[LASER], [(PERIOD, 1)])
        with self.assertLogs("framework.mw_chop", "INFO") as logs:
            self.assertEqual(c.stop(), [])
        self.assertIn("RF off (read back)", "\n".join(logs.output))
        self.assertFalse(self.mw.is_rf_on())
        self.assertIsNone(self.pulse.loop)
        self.assertEqual(self.pulse.last_constant[MW], 0)
        self.assertEqual(self.pulse.last_constant[LASER], 0)
        self.assertEqual(self.pulse.last_constant[REF], 0)
        self.assertEqual(self.pulse.last_constant[RELAY], 1)    # relay kept
        self.assertEqual(c.record(), chop.off_record())

    def test_a_failed_start_switches_rf_off_again(self):
        c = chop.MwChop(self.mw, self.pulse, CHANNELS, self.settings)
        with patch.object(self.pulse, "start_loop", side_effect=RuntimeError("stream failed")):
            with self.assertRaises(RuntimeError):
                c.start(1037.0)
        self.assertFalse(self.mw.is_rf_on())
        self.assertFalse(c.active)

    def test_stop_attempts_rf_off_even_if_the_loop_stop_fails(self):
        c = chop.MwChop(self.mw, self.pulse, CHANNELS, self.settings)
        c.start(1037.0)
        with patch.object(self.pulse, "stop_loop", side_effect=RuntimeError("gone")):
            problems = c.stop()
        self.assertEqual(len(problems), 1)
        self.assertIn("Pulse Streamer", problems[0])
        self.assertFalse(self.mw.is_rf_on())

    def test_gate_off_and_on_logged_reference_kept(self):
        c = chop.MwChop(self.mw, self.pulse, CHANNELS, self.settings)
        c.start(1037.0)
        reference = list(self.pulse.loop_patterns[REF])
        with self.assertLogs("framework.mw_chop", "INFO") as logs:
            c.gate_off()
            self.assertEqual(self.pulse.loop_patterns[MW], [(PERIOD, 0)])
            self.assertEqual(self.pulse.loop_patterns[REF], reference)
            self.assertEqual(self.pulse.loop_patterns[LASER], [(PERIOD, 1)])
            self.assertEqual(c.record()["gate"], chop.HELD_OFF)
            c.gate_on()
        text = "\n".join(logs.output)
        self.assertIn("held off", text)
        self.assertIn("restored", text)
        self.assertEqual(self.pulse.loop_patterns[MW][0], (PERIOD // 2, 0))
        self.assertTrue(self.mw.is_rf_on())

    def test_record_reads_the_sg386_back(self):
        c = chop.MwChop(self.mw, self.pulse, CHANNELS, self.settings)
        c.start(1037.0)
        self.mw.frequency = 2.8706e9      # what the instrument reports
        record = c.record()
        self.assertTrue(record["enabled"])
        self.assertEqual(record["frequency_hz"], 2.8706e9)
        self.assertEqual(record["frequency_source"], "read back")
        self.assertEqual(record["frequency_requested_hz"], 2.8705e9)
        self.assertEqual(record["power_dbm"], -12.0)
        self.assertTrue(record["rf_on"])
        self.assertEqual(record["phase_deg"], 180)
        self.assertEqual((record["reference_channel"], record["mw_channel"],
                          record["laser_channel"]), (REF, MW, LASER))
        self.assertTrue(record["laser_held_on"])
        text = chop.record_text(record)
        self.assertIn("MW chop on: 2.870600 GHz (read back), -12.0 dBm (read back), RF on, "
                      "phase 180°", text)
        with patch.object(self.mw, "get_power", side_effect=OSError("timeout")):
            record = c.record()
        self.assertEqual(record["power_source"], "requested")
        self.assertEqual(record["power_dbm"], -12.0)
        self.assertEqual(chop.record_text(chop.off_record()), "MW chop off")


class WindowTests(unittest.TestCase):

    def setUp(self):
        pulse_streamer_use.reset()
        self._dir = tempfile.TemporaryDirectory()
        self.mw = SimMicrowave()
        self.mw.connect()
        self.pulse = SimPulseStreamer(channel_map=CHANNELS)
        self.pulse.connect()
        self.pulse.set_digital_output(RELAY, True)
        self.camera = SimLockInCamera(pulse_streamer=self.pulse, channel_map=CHANNELS,
                                      shape=SHAPE)
        self.camera.connect()
        self.during_configure = []
        self.contexts = []
        configure = self.camera.configure

        def recording_configure(settings, context=None):
            self.during_configure.append(
                None if self.pulse.loop is None else self.pulse.loop["channels"])
            self.contexts.append(context)
            return configure(settings, context=context)

        self.camera.configure = recording_configure
        self.set_leds = []
        set_led = self.camera.set_led
        self.camera.set_led = lambda led: (self.set_leds.append(led), set_led(led))[1]
        hardware = {"lockin_camera": self.camera, "pulse_streamer": self.pulse,
                    "microwave": self.mw, "channels": CHANNELS}
        self.window = LockInCameraWindow(hardware, data_directory=self._dir.name,
                                         mw_power_dbm=lambda: -7.5)
        self.window.settle_spin.setValue(0)
        self.window.reference_combo.setCurrentText("External")
        self.window.show()

    def tearDown(self):
        window = self.window
        _wait(lambda: not window.burst_running())
        close_confirmation.close_without_confirmation(window)
        window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        pulse_streamer_use.reset()
        self._dir.cleanup()

    def _start_chop(self, phase=0):
        w = self.window
        w.mw_chop_check.setChecked(True)
        w.mw_phase_combo.setCurrentIndex(chop.PHASES_DEG.index(phase))
        w.reference_loop_button.setChecked(True)
        self.assertIsNotNone(w.mw_chop)

    def _run(self, start):
        self.assertTrue(start())
        self.assertTrue(_wait(lambda: not self.window.burst_running()))

    def test_section_controls_defaults_and_tooltips(self):
        w = self.window
        self.assertFalse(w.mw_chop_section.is_expanded())
        self.assertEqual(w.mw_chop_section.summary(), "Off")
        self.assertAlmostEqual(w.mw_frequency_spin.value(), 2.871354)
        self.assertEqual(w.mw_frequency_spin.decimals(), 6)
        self.assertEqual(w.mw_frequency_spin.suffix(), " GHz")
        self.assertEqual(w.mw_power_spin.value(), -7.5)        # the ODMR window's power
        self.assertEqual(w.mw_power_spin.suffix(), " dBm")
        self.assertEqual(w.mw_phase_combo.count(), 2)
        for widget in (w.mw_chop_check, w.mw_frequency_spin, w.mw_power_spin,
                       w.mw_phase_combo):
            self.assertTrue(widget.toolTip(), widget)
        w.mw_chop_check.setChecked(True)
        self.assertIn("On: 2.871354 GHz, -7.5 dBm, phase 0°", w.mw_chop_section.summary())

    def test_power_default_follows_odmr_until_edited(self):
        power = [-7.5]
        w = self.window
        w._mw_power_source = lambda: power[0]
        power[0] = -3.0
        w.refresh_mw_power_default()
        self.assertEqual(w.mw_power_spin.value(), -3.0)
        w.mw_power_spin.setValue(-20.0)        # the user's own value
        power[0] = 0.0
        w.refresh_mw_power_default()
        self.assertEqual(w.mw_power_spin.value(), -20.0)

    def test_run_and_stop_reference_with_mw_chop(self):
        w = self.window
        w.mw_frequency_spin.setValue(2.8705)
        w.mw_power_spin.setValue(-12.0)
        self._start_chop(phase=180)
        self.assertTrue(self.mw.is_rf_on())
        self.assertEqual(self.mw.frequency, 2.8705e9)
        self.assertEqual(self.mw.power, -12.0)
        self.assertEqual(self.pulse.loop["channels"], frozenset({REF, MW, LASER}))
        self.assertEqual(self.pulse.loop_patterns[MW][0], (PERIOD // 2, 0))
        self.assertEqual(self.pulse.loop_patterns[RELAY], [(PERIOD, 1)])
        # settings locked while running
        for widget in (w.mw_chop_check, w.mw_frequency_spin, w.mw_power_spin,
                       w.mw_phase_combo):
            self.assertFalse(widget.isEnabled())
        self.assertIn("MW chop 180° on ch2", w.loop_label.text())
        self.assertIn("Running", w.mw_chop_section.summary())
        w.reference_loop_button.setChecked(False)
        self.assertIsNone(w.mw_chop)
        self.assertFalse(self.mw.is_rf_on())
        self.assertIsNone(self.pulse.loop)
        self.assertEqual(self.pulse.last_constant[MW], 0)
        self.assertEqual(self.pulse.last_constant[LASER], 0)
        self.assertEqual(self.pulse.last_constant[RELAY], 1)
        self.assertIsNone(pulse_streamer_use.owner(self.pulse))
        self.assertTrue(w.mw_chop_check.isEnabled())

    def test_without_mw_chop_the_reference_is_unchanged(self):
        self.window.reference_loop_button.setChecked(True)
        self.assertEqual(self.pulse.loop["channels"], frozenset({REF}))
        self.assertFalse(self.mw.is_rf_on())
        self.assertIsNone(self.window.mw_chop)

    def test_close_stops_the_chop(self):
        self._start_chop()
        facts = " ".join(self.window.close_confirmation().facts)
        self.assertIn("RF off", facts)
        close_confirmation.close_without_confirmation(self.window)
        self.assertFalse(self.mw.is_rf_on())
        self.assertIsNone(self.pulse.loop)

    def test_replaced_loop_switches_rf_off(self):
        self._start_chop()
        self.pulse.reset_outputs()   # another sequence replaces the loop
        self.window._check_loop()
        self.assertFalse(self.mw.is_rf_on())
        self.assertIsNone(self.window.mw_chop)
        self.assertFalse(self.window.reference_loop_button.isChecked())

    def test_locks_odmr_refused_while_chopping_and_chop_refused_during_experiments(self):
        self._start_chop()
        self.assertIn("Lock-in Camera", pulse_streamer_use.busy_reason(self.pulse))
        self.window.reference_loop_button.setChecked(False)
        self.assertIsNone(pulse_streamer_use.busy_reason(self.pulse))
        self.window.on_experiment_started("ODMR")
        self.window.mw_chop_check.setChecked(True)
        self.assertFalse(self.window.reference_loop_button.isEnabled())
        with patch.object(QMessageBox, "warning") as warning:
            self.assertFalse(self.window.start_reference())
        warning.assert_called_once()
        self.assertFalse(self.mw.is_rf_on())
        self.assertIsNone(self.pulse.loop)

    def test_unavailable_without_a_microwave_source(self):
        # One window only: two live LockInCameraWindows share the ImageView
        # name "LockInImage" (pyqtgraph's view registry).
        w = self.window
        w.mw_chop_check.setChecked(True)
        w.microwave = None
        w._update_controls()
        self.assertFalse(w.mw_chop_check.isEnabled())
        self.assertFalse(w.mw_chop_check.isChecked())
        self.assertIn("SG386", w.mw_chop_check.toolTip())

    def test_burst_metadata_and_configure_line_record_the_chop(self):
        self._start_chop(phase=0)
        with self.assertLogs("hardware.lockin_camera.sim_lockin_camera", "INFO") as logs:
            self._run(self.window.start_burst)
        line = [entry for entry in logs.output if "Lock-in camera:" in entry][-1]
        self.assertIn("MW chop on: 2.871354 GHz (read back), -7.5 dBm (read back), RF on, "
                      "phase 0°, MW switch ch2 chopping, laser ch1 held on", line)
        record = self.window.last_result["mw_chop"]
        self.assertTrue(record["enabled"])
        self.assertEqual(record["frequency_source"], "read back")
        self.assertEqual(record["phase_deg"], 0)
        paths = self.window.save_burst()
        meta = json.loads(paths[1].read_text(encoding="utf-8"))
        self.assertEqual(meta["mw_chop"]["frequency_hz"], 2.871354e9)
        self.assertEqual(meta["mw_chop"]["power_dbm"], -7.5)
        self.assertTrue(meta["mw_chop"]["rf_on"])
        self.assertEqual(meta["mw_chop"]["gate"], chop.CHOPPING)

    def test_burst_without_chop_records_it_off(self):
        w = self.window
        w.reference_loop_button.setChecked(True)
        self._run(w.start_burst)
        self.assertEqual(w.last_result["mw_chop"], chop.off_record())
        self.assertEqual(self.contexts[-1], "MW chop off")
        meta = json.loads(w.save_burst()[1].read_text(encoding="utf-8"))
        self.assertEqual(meta["mw_chop"], {"enabled": False, "gate": None})

    def test_background_holds_the_mw_switch_off_and_restores_the_chop(self):
        self._start_chop(phase=180)
        with self.assertLogs("framework.mw_chop", "INFO") as logs:
            self._run(self.window.take_background)
        text = "\n".join(logs.output)
        self.assertIn("held off for the background", text)
        self.assertIn("chop restored after the background", text)
        # during the background burst: reference and laser, no MW switch
        self.assertEqual(self.during_configure[-1], frozenset({REF, LASER}))
        self.assertIn("background (MW chop off)", self.contexts[-1])
        self.assertIn(chop.HELD_OFF, self.contexts[-1])
        # afterwards: the chop again, RF still on
        self.assertEqual(self.pulse.loop["channels"], frozenset({REF, MW, LASER}))
        self.assertEqual(self.pulse.loop_patterns[MW][0], (PERIOD // 2, 0))
        self.assertTrue(self.mw.is_rf_on())
        self.assertEqual(self.set_leds, [])        # LED path not used (LED off)
        bg = self.window.background
        self.assertEqual(bg.method, "MW chop off")
        meta = bg.metadata()
        self.assertEqual(meta["background"], "MW chop off")
        self.assertEqual(meta["mw_chop"]["gate"], chop.HELD_OFF)
        self.assertEqual(meta["led"], "LED off")
        self.assertIn("MW switch held off", self.window.status_label.text())
        # a burst with the chop: the background applies
        self._run(self.window.start_burst)
        self.assertIsNone(self.window.burst_background_problem())
        saved = json.loads(self.window.save_burst()[1].read_text(encoding="utf-8"))
        self.assertEqual(saved["background"]["background"], "MW chop off")

    def test_background_failure_still_restores_the_chop(self):
        self._start_chop()
        with patch.object(self.camera, "acquire_burst", side_effect=RuntimeError("timeout")):
            self._run(self.window.take_background)
        self.assertIn("timeout", self.window.status_label.text())
        self.assertEqual(self.pulse.loop["channels"], frozenset({REF, MW, LASER}))
        self.assertEqual(self.window.mw_chop.gate, chop.CHOPPING)
        self.assertIsNone(self.window.background)

    def test_background_with_the_led_on_also_switches_its_modulation_off(self):
        w = self.window
        w.led_check.setChecked(True)
        self._start_chop()
        self._run(w.take_background)
        self.assertEqual(w.background.method, bgmod.METHOD_BOTH)
        self.assertFalse(self.camera.settings.led.modulation)  # background burst
        self.assertTrue(self.set_leds[-1].modulation)          # LED restored after it
        self.assertEqual(self.pulse.loop["channels"], frozenset({REF, MW, LASER}))

    def test_background_without_chop_is_stale_once_the_laser_is_held_on(self):
        w = self.window
        w.reference_combo.setCurrentText("Internal")
        self._run(w.take_background)
        self.assertEqual(w.background.method, bgmod.METHOD_NONE)
        self.assertIsNone(w.background_problem())
        self._start_chop()
        self.assertIn("laser (MW chop)", w.background_problem())

    def test_background_mismatch_compares_the_laser_only_when_given(self):
        settings = {"reference_source": "Internal"}
        self.assertEqual(bgmod.mismatch(settings, settings), [])
        self.assertEqual(bgmod.mismatch(settings, settings, background_laser=False,
                                        laser=True), ["laser (MW chop)"])
        self.assertEqual(bgmod.mismatch(settings, settings, background_laser=True,
                                        laser=True), [])


class MainWindowTests(unittest.TestCase):
    """The real MainWindow in --sim with a simulated lock-in camera."""

    def setUp(self):
        pulse_streamer_use.reset()
        from gui.main_window import MainWindow
        from tests.test_lockin_camera_hardware_manager import _small_sim
        from tests.test_lockin_camera_window import _ConfigWithLockIn
        with patch("gui.main_window.ConfigManager", _ConfigWithLockIn), \
                patch("hardware.hardware_manager.SimLockInCamera", _small_sim):
            self.main = MainWindow(sim=True)

    def tearDown(self):
        main = self.main
        if not main._shut_down:
            main._shutdown_hardware()
        main.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        pulse_streamer_use.reset()

    def test_odmr_power_default_and_odmr_refused_while_chopping(self):
        main = self.main
        main.open_odmr_window()
        odmr = main.odmr_window
        odmr.panel.mw_power_spin.setValue(-4.0)
        main.open_lockin_camera_window()
        window = main.lockin_camera_window
        self.assertEqual(window.mw_power_spin.value(), -4.0)
        microwave = main.hardware["microwave"]
        window.mw_chop_check.setChecked(True)
        window.reference_loop_button.setChecked(True)
        self.assertTrue(microwave.is_rf_on())
        started = []
        odmr.run_started.connect(lambda *a: started.append(a))
        with patch("gui.odmr_window.QMessageBox.critical") as critical:
            odmr.request_start()
        critical.assert_called_once()
        self.assertIn("Pulse Streamer in use", critical.call_args[0][1])
        self.assertEqual(started, [])
        self.assertTrue(microwave.is_rf_on())             # the chop is untouched
        window.reference_loop_button.setChecked(False)
        self.assertFalse(microwave.is_rf_on())
        self.assertIsNone(main.hardware["pulse_streamer"].loop)


if __name__ == "__main__":
    unittest.main()
