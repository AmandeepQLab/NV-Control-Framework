"""Lock-in Camera window (simulated camera and Pulse Streamer).

Layout rules (tooltips, folded sections, defaults), a test burst, the
reference loop, the Pulse Streamer lock in both directions (window refuses
during an experiment; ODMR / Zero Field refuse while the window holds the
Pulse Streamer), closing, and the real MainWindow (--sim) with a
"lockInCamera" section: Hardware-card button, experiment lock, burst
threads in the close-safety registry, release at exit.
"""

import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PyQt6.QtCore import QCoreApplication, QEvent
from PyQt6.QtWidgets import (
    QAbstractButton, QAbstractSpinBox, QApplication, QComboBox, QMessageBox,
)

_APP = QApplication.instance() or QApplication(sys.argv[:1])

from framework import pulse_streamer_use  # noqa: E402
from gui import close_confirmation  # noqa: E402
from gui.lockin_camera_window import OWNER, LockInCameraWindow  # noqa: E402
from hardware.lockin_camera.sim_lockin_camera import SimLockInCamera  # noqa: E402
from hardware.pulse_streamer.sim_pulse_streamer import SimPulseStreamer  # noqa: E402

CHANNELS = {"greenLaser": 1, "MW": 2, "flipMF_X": 6, "lockInReference": 4}


def _wait(predicate, timeout_s=10.0):
    end = time.monotonic() + timeout_s
    while not predicate() and time.monotonic() < end:
        _APP.processEvents()
        time.sleep(0.005)
    _APP.processEvents()
    return predicate()


def _destroy(window):
    window.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


class WindowTests(unittest.TestCase):
    def setUp(self):
        pulse_streamer_use.reset()
        self.pulse = SimPulseStreamer(channel_map=CHANNELS)
        self.pulse.connect()
        self.pulse.set_digital_output(6, True)
        self.camera = SimLockInCamera(pulse_streamer=self.pulse, channel_map=CHANNELS,
                                      shape=(24, 20))
        self.camera.connect()
        self.hardware = {"lockin_camera": self.camera, "pulse_streamer": self.pulse,
                         "channels": CHANNELS}
        self.window = LockInCameraWindow(self.hardware)
        self.window.settle_spin.setValue(0)
        self.window.show()

    def tearDown(self):
        window = self.window
        _wait(lambda: not window.burst_running())
        close_confirmation.close_without_confirmation(window)
        _destroy(window)
        pulse_streamer_use.reset()

    def _burst(self):
        self.assertTrue(self.window.start_burst())
        self.assertTrue(_wait(lambda: not self.window.burst_running()))

    def test_every_control_has_a_tooltip(self):
        controls = (self.window.findChildren(QAbstractButton)
                    + self.window.findChildren(QAbstractSpinBox)
                    + self.window.findChildren(QComboBox))
        missing = [type(c).__name__ + ":" + (getattr(c, "text", lambda: "")() or c.objectName())
                   for c in controls if c.isVisibleTo(self.window) and not c.toolTip()
                   and c.window() is self.window
                   and not type(c).__module__.startswith("pyqtgraph")
                   and c.objectName() not in ("qt_spinbox_lineedit",)]
        self.assertEqual(missing, [])

    def test_defaults_and_fold_states(self):
        w = self.window
        self.assertEqual(w.frequency_spin.value(), 1037.0)
        self.assertEqual(w.sensitivity_spin.value(), 0.05)
        self.assertEqual(w.deviation_spin.value(), 2)
        self.assertEqual(w.reference_combo.currentText(), "Internal")
        for section in (w.external_section, w.led_section, w.acquisition_section):
            self.assertFalse(section.is_expanded(), section.title())
        self.assertEqual(w.led_section.summary(), "Off")
        self.assertIn("FI2", w.external_section.summary())
        self.assertEqual(w.reference_loop_button.text(), "Run reference on ch4")

    def test_led_burst_shows_beat_and_statistics(self):
        w = self.window
        w.led_check.setChecked(True)
        w.frames_spin.setValue(60)
        self._burst()
        self.assertIsNone(w.last_error)
        self.assertIn("+10.000 Hz", w.result_labels["beat"].text())
        self.assertIn("likely defective", w.result_labels["i"].text())
        self.assertIn("(exact)", w.readback_labels["reference"].text())
        self.assertIn("Internal, recording trigger off", w.readback_labels["settings"].text())
        self.assertIsNone(pulse_streamer_use.owner(self.pulse))  # released after burst

    def test_external_without_reference_times_out_with_hint(self):
        # No reference channel: the window can't loop one (the burst would
        # otherwise start it itself), so the camera waits and times out.
        w = self.window
        w.reference_channel = None
        w.reference_combo.setCurrentText("External")
        w.timeout_spin.setValue(0.5)
        with self.assertLogs("gui.lockin_camera_window", "WARNING"):
            self._burst()
        self.assertIn("no reference on FI2?", w.status_label.text())
        self.assertIsNone(self.pulse.loop)

    def test_reference_loop_and_external_burst(self):
        w = self.window
        w.reference_combo.setCurrentText("External")
        w.reference_loop_button.setChecked(True)
        self.assertEqual(self.pulse.loop["period_ns"], 964320)
        self.assertEqual(self.pulse.loop_patterns[2], [(964320, 0)])   # MW LOW
        self.assertEqual(self.pulse.loop_patterns[6], [(964320, 1)])   # relay held
        self.assertEqual(pulse_streamer_use.owner(self.pulse), OWNER)
        self.assertFalse(w.frequency_spin.isEnabled())
        self.assertAlmostEqual(w.get_settings().reference_frequency_hz, 1e9 / 964320)
        self._burst()
        self.assertIsNone(w.last_error)
        self.assertIn("upper limit, not measured", w.readback_labels["reference"].text())
        self.assertIn("External on FI2, recording trigger off",
                      w.readback_labels["settings"].text())
        self.assertIn("nominal", w.result_labels["frame_rate"].text())
        self.assertEqual(pulse_streamer_use.owner(self.pulse), OWNER)  # loop still holds it
        w.reference_loop_button.setChecked(False)
        self.assertIsNone(self.pulse.loop)
        self.assertEqual(self.pulse.last_constant, {1: 0, 2: 0, 6: 1, 4: 0})
        self.assertIsNone(pulse_streamer_use.owner(self.pulse))

    def test_recording_trigger_shown_in_settings_line(self):
        w = self.window
        w.reference_combo.setCurrentText("External")
        w.recording_combo.setCurrentText("FI2")
        w.reference_loop_button.setChecked(True)
        self._burst()
        self.assertIsNone(w.last_error)
        self.assertIn("External on FI2, recording trigger FI2",
                      w.readback_labels["settings"].text())
        self.assertEqual(w.last_result["burst"].metadata()["recording_trigger"], "FI2")
        w.reference_loop_button.setChecked(False)

    def test_loop_replaced_elsewhere_is_noticed(self):
        w = self.window
        w.reference_loop_button.setChecked(True)
        with self.assertLogs(level="WARNING"):
            self.pulse.reset_outputs()          # an experiment's stream
            w._check_loop()
        self.assertFalse(w.reference_loop_button.isChecked())
        self.assertIsNone(pulse_streamer_use.owner(self.pulse))

    def test_refused_while_an_experiment_runs(self):
        w = self.window
        w.on_experiment_started("ODMR", False)
        self.assertFalse(w.burst_button.isEnabled())
        self.assertFalse(w.reference_loop_button.isEnabled())
        with patch.object(QMessageBox, "warning") as warning:
            self.assertFalse(w.start_burst())
            self.assertFalse(w.start_reference())
        self.assertEqual(warning.call_count, 2)
        self.assertIsNone(self.pulse.loop)
        self.assertEqual(self.camera.bursts, 0)
        w.on_experiment_finished()
        self.assertTrue(w.burst_button.isEnabled())
        self.assertTrue(w.reference_loop_button.isEnabled())

    def test_experiments_refused_while_the_window_holds_the_pulse_streamer(self):
        from gui.odmr_window import ODMRWindow
        from gui.zero_field_window import ZeroFieldWindow

        self.window.reference_loop_button.setChecked(True)
        stub = SimpleNamespace(hardware=self.hardware)
        with patch.object(QMessageBox, "critical") as critical:
            self.assertFalse(ODMRWindow._preflight_pulse_streamer(stub))
        self.assertIn("Lock-in Camera window", critical.call_args.args[2])
        stub._pulse_streamer_busy = lambda: ZeroFieldWindow._pulse_streamer_busy(stub)
        reason = ZeroFieldWindow._start_run(stub, {"save_data": False}, Path("."),
                                            interactive=False)
        self.assertIn("in use by the Lock-in Camera window", reason)
        self.window.reference_loop_button.setChecked(False)
        self.assertTrue(ODMRWindow._preflight_pulse_streamer(stub))

    def test_close_stops_loop_and_led(self):
        w = self.window
        w.led_check.setChecked(True)
        w.reference_loop_button.setChecked(True)
        confirmation = w.close_confirmation()
        self.assertIn("reference on ch4 stops", confirmation.text())
        self.assertIn("LED test generator is switched off", confirmation.text())
        self.assertEqual(confirmation.confirm_text, "Close")
        with close_confirmation.auto_answer(False):
            w.close()
        self.assertTrue(w.isVisible())
        self.assertIsNotNone(self.pulse.loop)
        with close_confirmation.auto_answer(True):
            w.close()
        self.assertFalse(w.isVisible())
        self.assertIsNone(self.pulse.loop)
        self.assertIsNone(pulse_streamer_use.owner(self.pulse))

    def test_close_during_burst_waits_for_it(self):
        w = self.window
        w.reference_combo.setCurrentText("External")
        w.timeout_spin.setValue(0.5)
        w.start_burst()
        self.assertIn("test burst is running", w.close_confirmation().text())
        with close_confirmation.auto_answer(True):
            w.close()
            self.assertTrue(w.isVisible())
            self.assertTrue(_wait(lambda: not w.isVisible()))
        self.assertIsNone(self.pulse.loop)          # the burst's reference stopped


class _ConfigWithLockIn:
    """ConfigManager stand-in for MainWindow: the real setupInfo.json plus
    a simulated "lockInCamera" section and channel, in memory only."""

    def __new__(cls, path):
        from tests.test_lockin_camera_hardware_manager import config_with_lockin

        config = config_with_lockin()
        config.load = lambda: None
        return config


class MainWindowIntegrationTests(unittest.TestCase):
    def setUp(self):
        pulse_streamer_use.reset()
        from gui.main_window import MainWindow
        from tests.test_lockin_camera_hardware_manager import _small_sim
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

    def test_button_window_lock_and_exit(self):
        main = self.main
        self.assertTrue(main.open_lockin_camera_button.isEnabled())
        self.assertTrue(main.hardware_group.isAncestorOf(main.open_lockin_camera_button))
        main.open_lockin_camera_button.click()
        window = main.lockin_camera_window
        self.assertIsNotNone(window)
        main.open_lockin_camera_window()
        self.assertIs(main.lockin_camera_window, window)  # reused

        main.experiment_started.emit("ODMR", False)
        self.assertFalse(window.burst_button.isEnabled())
        main.experiment_finished.emit()
        self.assertTrue(window.burst_button.isEnabled())

        window.settle_spin.setValue(0)
        window.reference_loop_button.setChecked(True)
        self.assertTrue(window.start_burst())
        self.assertIn(window.worker_thread(), main._worker_threads)
        self.assertIsNone(main._finishing_worker_threads())  # a running burst, not finishing
        self.assertTrue(_wait(lambda: not main._worker_threads))
        self.assertIn("Lock-in reference on the Pulse Streamer stops.",
                      main.close_confirmation().text())

        camera = main.hardware["lockin_camera"]
        pulse = main.hardware["pulse_streamer"]
        main._shutdown_hardware()
        self.assertIsNone(main.lockin_camera_window)
        self.assertIsNone(pulse.loop)
        self.assertTrue(camera.closed)
        rows = {label: state for label, state, _ in main.hw_manager.shutdown_rows}
        self.assertEqual(rows["Lock-in camera"], "OK")


class _ConfigWithoutLockIn:
    """The real setupInfo.json without a "lockInCamera" section (setup-1)."""

    def __new__(cls, path):
        from tests.test_lockin_camera_hardware_manager import config_with_lockin

        config = config_with_lockin(section=None, reference_channel=False)
        config.load = lambda: None
        return config


class MainWindowWithoutLockInTests(unittest.TestCase):
    def test_button_disabled_without_section(self):
        from gui.main_window import MainWindow
        with patch("gui.main_window.ConfigManager", _ConfigWithoutLockIn):
            main = MainWindow(sim=True)
        try:
            self.assertFalse(main.open_lockin_camera_button.isEnabled())
            self.assertIn("lockInCamera", main.open_lockin_camera_button.toolTip())
            self.assertNotIn("lockin_camera", main.hardware)
        finally:
            main._shutdown_hardware()
            main.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


if __name__ == "__main__":
    unittest.main()
