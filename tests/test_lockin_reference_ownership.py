"""Lock-in Camera window: who runs the reference loop (sim).

Each action (test burst, background, lock-in ODMR sweep) starts the loop
itself when it is off, waits a settle time, and stops it again when it ends,
fails or is stopped; a loop the user started with "Run reference" is left
running and is as it was afterwards. The background stays valid across a
loop stop/start and becomes stale on the listed setting changes. The
reference indicator, the sweep's Start/Stop toggle and the left panel's
width during a sweep with long status lines.
"""

import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import h5py
from PyQt6.QtCore import QCoreApplication, QEvent
from PyQt6.QtWidgets import QApplication, QMessageBox

_APP = QApplication.instance() or QApplication(sys.argv[:1])

from framework import pulse_streamer_use  # noqa: E402
from gui import close_confirmation, style  # noqa: E402
from gui import lockin_camera_window as lcw  # noqa: E402
from gui.lockin_camera_window import LockInCameraWindow  # noqa: E402
from gui.widgets import run_button  # noqa: E402
from hardware.lockin_camera.sim_lockin_camera import SimLockInCamera  # noqa: E402
from hardware.microwave.sim_microwave import SimMicrowave  # noqa: E402
from hardware.pulse_streamer.sim_pulse_streamer import SimPulseStreamer  # noqa: E402

REF, START, MW, LASER = 4, 0, 2, 1
CHANNELS = {"lockInReference": REF, "lockInStartTrigger": START, "MW": MW,
            "greenLaser": LASER, "flipMF_X": 6}
SHAPE = (24, 20)


def _wait(predicate, timeout_s=20.0):
    end = time.monotonic() + timeout_s
    while not predicate() and time.monotonic() < end:
        _APP.processEvents()
        time.sleep(0.002)
    _APP.processEvents()
    return predicate()


class SettleTimeTests(unittest.TestCase):

    def test_at_least_50_ms_and_four_passes(self):
        self.assertEqual(lcw.loop_settle_s(964320), 0.05)          # 4 x 0.96 ms
        self.assertEqual(lcw.loop_settle_s(8 * 964320), 0.05)      # 4 x 7.7 ms
        self.assertAlmostEqual(lcw.loop_settle_s(16 * 964320), 4 * 16 * 964320e-9)
        self.assertAlmostEqual(lcw.loop_settle_s(64 * 964320), 4 * 64 * 964320e-9)


class _WindowCase(unittest.TestCase):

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
        self.streams = []
        start_loop = self.pulse.start_loop

        def recording_start_loop(period, windows, *args, **kwargs):
            self.streams.append(frozenset(windows))
            return start_loop(period, windows, *args, **kwargs)
        self.pulse.start_loop = recording_start_loop
        hardware = {"lockin_camera": self.camera, "pulse_streamer": self.pulse,
                    "microwave": self.mw, "channels": CHANNELS}
        self.window = LockInCameraWindow(hardware, data_directory=self._dir.name)
        w = self.window
        self.settles = []
        # In the worker thread: only plain attributes are read here.
        w.loop_sleep = lambda s: self.settles.append(
            (s, self.pulse.loop is not None, w.loop_owner))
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

    def assert_state(self, state, text):
        w = self.window
        self.assertEqual(w.reference_state, state)
        self.assertIn(lcw.REFERENCE_STATE_COLORS[state], w.reference_state_dot.styleSheet())
        self.assertIn(text, w.reference_state_label.text())

    def assert_off(self):
        w = self.window
        self.assertIsNone(self.pulse.loop)
        self.assertIsNone(w.loop_owner)
        self.assertFalse(w.reference_loop_button.isChecked())
        self.assertFalse(self.mw.is_rf_on())
        self.assert_state(lcw.REFERENCE_OFF, "Reference: off")

    def start_manual(self, chop_on=False):
        w = self.window
        w.mw_chop_check.setChecked(chop_on)
        w.reference_loop_button.setChecked(True)
        self.assertEqual(w.loop_owner, lcw.LOOP_MANUAL)
        self.assert_state(lcw.REFERENCE_MANUAL, "Reference: running (manual)")
        return dict(self.pulse.loop)


class ActionLoopTests(_WindowCase):

    def test_test_burst_starts_and_stops_the_loop(self):
        w = self.window
        self.assertTrue(w.start_burst())
        # Started before the worker: owned, indicator blue, button checked
        # and disabled with the action named.
        self.assertIsNotNone(self.pulse.loop)
        self.assertEqual(w.loop_owner, lcw.LOOP_BURST)
        self.assert_state(lcw.REFERENCE_ACTION, "Reference: running (burst)")
        self.assertIn("f_ref 1037.0002 Hz, normal, MW modulation off",
                      w.reference_state_label.text())
        self.assertTrue(w.reference_loop_button.isChecked())
        self.assertFalse(w.reference_loop_button.isEnabled())
        self.assertIn("In use by the test burst", w.reference_loop_button.toolTip())
        self._done()
        self.assertIsNone(w.last_error)
        self.assertEqual(self.settles, [(0.05, True, lcw.LOOP_BURST)])
        self.assert_off()
        self.assertTrue(w.reference_loop_button.isEnabled())
        self.assertIn("Reference stopped: it was started for the test burst",
                      w.status_label.text())
        self.assertIsNone(pulse_streamer_use.owner(self.pulse))

    def test_background_with_mw_chop_starts_and_stops_the_loop(self):
        w = self.window
        w.mw_chop_check.setChecked(True)
        self.assertTrue(w.take_background())
        self.assertEqual(w.loop_owner, lcw.LOOP_BACKGROUND)
        self.assertTrue(self.mw.is_rf_on())
        self.assert_state(lcw.REFERENCE_ACTION, "running (background)")
        self.assertIn("MW chop on", w.reference_state_label.text())
        self._done()
        self.assertIsNotNone(w.background)
        self.assertEqual(w.background.method, "MW chop off")
        # chop started, MW held low for the background, chop restored; stopped.
        self.assertEqual(self.streams, [frozenset({REF, MW, LASER}), frozenset({REF, LASER}),
                                        frozenset({REF, MW, LASER})])
        self.assertEqual(self.settles, [(0.05, True, lcw.LOOP_BACKGROUND)])
        self.assert_off()

    def test_sweep_starts_and_stops_the_loop(self):
        w = self.window
        self.assertTrue(w.sweep.start())
        self.assertEqual(w.loop_owner, lcw.LOOP_SWEEP)
        self.assert_state(lcw.REFERENCE_ACTION, "running (sweep)")
        self.assertIn("In use by the lock-in ODMR sweep", w.reference_loop_button.toolTip())
        self._done()
        # The loop start, then after the background's gate off and gate on
        # (each re-streams the loop; the same settle as a loop start).
        self.assertEqual(self.settles, [(0.05, True, lcw.LOOP_SWEEP)] * 3)
        self.assertIn("reference stopped, RF off", w.status_label.text())
        self.assert_off()

    def test_quarter_period_burst_settles_four_passes(self):
        w = self.window
        w.quarter_check.setChecked(True)
        w.start_divider_spin.setValue(16)
        self.assertTrue(w.start_burst())
        self.assertIn("quarter-period N 16, t_off 60 µs", w.reference_state_label.text())
        self._done()
        self.assertIsNone(w.last_error)
        self.assertAlmostEqual(self.settles[0][0], 4 * 16 * 964320e-9)
        self.assert_off()

    def test_manual_loop_left_running_and_unchanged(self):
        w = self.window
        loop = self.start_manual()
        streams = len(self.streams)
        for action in (w.start_burst, w.take_background):
            self.assertTrue(action())
            self.assertFalse(w.reference_loop_button.isEnabled())
            self._done()
            self.assertIsNone(w.last_error)
            self.assertEqual(self.pulse.loop["windows"], loop["windows"])
            self.assertEqual(w.loop_owner, lcw.LOOP_MANUAL)
            self.assert_state(lcw.REFERENCE_MANUAL, "Reference: running (manual)")
            self.assertTrue(w.reference_loop_button.isChecked())
            self.assertTrue(w.reference_loop_button.isEnabled())
        self.assertEqual(len(self.streams), streams)        # nothing re-streamed
        self.assertEqual(self.settles, [])                  # no extra wait

    def test_manual_mw_chop_left_running_through_background_and_sweep(self):
        w = self.window
        loop = self.start_manual(chop_on=True)
        self.assertTrue(w.take_background())
        self._done()
        # only the MW channel held low during the background, then as before
        self.assertEqual(self.streams[-2:], [frozenset({REF, LASER}),
                                             frozenset({REF, MW, LASER})])
        self.assertEqual(self.pulse.loop["windows"], loop["windows"])
        self.assertTrue(self.mw.is_rf_on())
        self.assertTrue(w.sweep.start())
        self._done()
        self.assertEqual(self.pulse.loop["windows"], loop["windows"])
        self.assertEqual(w.loop_owner, lcw.LOOP_MANUAL)
        self.assertTrue(self.mw.is_rf_on())
        self.assertAlmostEqual(self.mw.get_frequency(), w.mw_chop.settings.frequency_hz)
        self.assertIn("MW chop back at", w.status_label.text())

    def test_failed_burst_and_background_stop_the_loop(self):
        w = self.window
        w.mw_chop_check.setChecked(True)
        for action in (w.start_burst, w.take_background):
            with patch.object(self.camera, "acquire_burst", side_effect=RuntimeError("no data")):
                self.assertTrue(action())
                self._done()
            self.assertIn("no data", w.last_error)
            self.assert_off()

    def test_stopped_sweep_stops_the_loop(self):
        w = self.window
        s = w.sweep
        s.settle_spin.setValue(1)
        calls = []

        def sleep(_seconds):
            calls.append(_seconds)
            if len(calls) == 4:
                s.worker.request_stop()
        s.sleep = sleep
        self.assertTrue(s.start())
        self._done()
        self.assertTrue(s.summary["stopped"])
        self.assert_off()

    def test_loop_start_failure_refuses_the_action(self):
        w = self.window
        with patch.object(self.pulse, "start_reference_loop",
                          side_effect=RuntimeError("Pulse Streamer unreachable")), \
                patch.object(QMessageBox, "critical") as critical:
            self.assertFalse(w.start_burst())
        self.assertIn("Pulse Streamer unreachable", critical.call_args[0][2])
        self.assertFalse(w.busy())
        self.assertIsNone(self.pulse.loop)
        self.assertIsNone(pulse_streamer_use.owner(self.pulse))
        self.assert_state(lcw.REFERENCE_ERROR, "Reference: error")
        # the next successful start clears it
        self.start_manual()


class IndicatorTests(_WindowCase):

    def test_states_and_tooltip(self):
        w = self.window
        self.assert_state(lcw.REFERENCE_OFF, "Reference: off")
        for state in ("off", "manual", "sweep / burst / background", "error"):
            self.assertIn(state, w.reference_state_label.toolTip())
        w.quarter_check.setChecked(True)
        self.start_manual(chop_on=True)
        self.assertIn("f_ref 1037.0002 Hz, quarter-period N 8, t_off 60 µs, MW chop on",
                      w.reference_state_label.text())
        # The loop is replaced by another sequence: error until restarted.
        with self.assertLogs("gui.lockin_camera_window", "WARNING"):
            self.pulse.stop_loop()
            w._check_loop()
        self.assert_state(lcw.REFERENCE_ERROR, "replaced by another sequence")
        self.assertFalse(w.reference_loop_button.isChecked())
        self.assertIn("reference error", w.lockin_section.summary())
        w.reference_loop_button.setChecked(True)
        self.assert_state(lcw.REFERENCE_MANUAL, "running (manual)")
        w.reference_loop_button.setChecked(False)
        self.assert_off()


class BackgroundValidityTests(_WindowCase):

    def test_valid_across_loop_stop_and_start(self):
        w = self.window
        w.mw_chop_check.setChecked(True)
        self.assertTrue(w.take_background())       # starts and stops the loop itself
        self._done()
        self.assertIsNone(w.background_problem())
        self.start_manual(chop_on=True)
        self.assertIsNone(w.background_problem())
        w.reference_loop_button.setChecked(False)
        self.assertIsNone(w.background_problem())
        self.assertFalse(w.background_warning.isVisible())
        self.assertTrue(w.start_burst())           # starts the loop again
        self._done()
        self.assertIsNotNone(w.background_for_burst())

    def _stale_after(self, change, undo, name):
        w = self.window
        with self.assertLogs("gui.lockin_camera_window", "INFO") as logs:
            change()
        self.assertIn(name, w.background_problem() or "")
        self.assertTrue(any("background marked stale" in line and name in line
                            for line in logs.output), logs.output)
        self.assertIn(name, w.background_warning.text())
        undo()
        self.assertIsNone(w.background_problem(), name)

    def test_stale_on_each_listed_change(self):
        w = self.window
        w.mw_chop_check.setChecked(True)
        w.quarter_check.setChecked(True)
        self.assertTrue(w.take_background())
        self._done()
        self.assertIsNone(w.background_problem())

        def spin(widget, value):
            old = widget.value()
            return (lambda: widget.setValue(value)), (lambda: widget.setValue(old))

        def check(widget, value):
            return (lambda: widget.setChecked(value)), (lambda: widget.setChecked(not value))
        coupling = w.coupling_combo.currentText()
        cases = [
            (*spin(w.sensitivity_spin, 0.1), "sensitivity"),
            ((lambda: w.coupling_combo.setCurrentText("DC" if coupling == "AC" else "AC")),
             (lambda: w.coupling_combo.setCurrentText(coupling)), "coupling"),
            (*spin(w.n_periods_spin, 20), "periods/frame"),
            (*spin(w.frames_spin, 8), "frames"),
            (*spin(w.start_divider_spin, 16), "start-trigger divider N"),
            (*check(w.mw_chop_check, False), "laser (MW chop)"),
            (*check(w.quarter_check, False), "quarter-period triggering"),
        ]
        for change, undo, name in cases:
            self._stale_after(change, undo, name)
        # f_ref and the reference mode (quarter-period off for the combo)
        w.quarter_check.setChecked(False)
        w.clear_background()
        self.assertTrue(w.take_background())
        self._done()
        self.assertIsNone(w.background_problem())
        self._stale_after(*spin(w.frequency_spin, 1100.0), "frequency")
        self._stale_after(lambda: w.reference_combo.setCurrentText("Internal"),
                          lambda: w.reference_combo.setCurrentText("External"), "reference")


class SweepToggleTests(_WindowCase):

    def assert_button(self, text, state, enabled):
        b = self.window.sweep.start_button
        self.assertEqual(b.text(), text)
        self.assertEqual(b.styleSheet(), run_button.run_button_stylesheet(state))
        self.assertEqual(b.isEnabled(), enabled)
        self.assertTrue(b.toolTip())

    def test_idle_running_stopping_idle_and_partial_data_saved(self):
        w = self.window
        s = w.sweep
        s.settle_spin.setValue(1)
        self.assert_button("Start sweep", run_button.IDLE, True)
        self.assertIn("Start the lock-in ODMR sweep", s.start_button.toolTip())
        gate = threading.Event()
        calls = []

        def sleep(_seconds):          # worker thread
            calls.append(_seconds)
            if len(calls) == 4:       # 2 background settles, point 1, point 2: hold
                gate.wait(10)
        s.sleep = sleep
        s.start_button.click()
        self.assertTrue(s.running())
        self.assert_button("Stop sweep", run_button.RUNNING, True)
        self.assertIn("Stop the sweep after the current burst", s.start_button.toolTip())
        self.assertTrue(_wait(lambda: s.data is not None and int(s.data.measured().sum()) >= 1))
        s.start_button.click()        # stop
        self.assert_button("Stopping…", run_button.BLOCKED, False)
        self.assertIn("Stopping", s.start_button.toolTip())
        gate.set()
        self._done()
        self.assert_button("Start sweep", run_button.IDLE, True)
        self.assertTrue(s.summary["stopped"])
        measured = int(s.data.measured().sum())
        self.assertTrue(1 <= measured < 5)
        with h5py.File(s.saved_paths[0], "r") as f:
            meta = json.loads(f.attrs["metadata_json"])
        self.assertTrue(meta["stopped"])
        self.assertEqual(meta["points_measured"], measured)

    def test_blocked_during_a_burst(self):
        w = self.window
        self.assertTrue(w.start_burst())
        self.assert_button("Start sweep", run_button.BLOCKED, False)
        self._done()
        self.assert_button("Start sweep", run_button.IDLE, True)


class LeftPanelWidthTests(_WindowCase):

    def test_width_kept_through_a_sweep_with_long_status_lines(self):
        w = self.window
        long_dir = Path(self._dir.name) / ("a_long_folder_name_without_any_spaces_" * 3)
        w.data_directory = long_dir
        w.resize(1250, 820)
        _APP.processEvents()
        left = w.main_splitter.widget(0)
        sizes = w.main_splitter.sizes()
        hint = left.minimumSizeHint().width()
        column = w.control_scroll_area.widget().minimumSizeHint().width()
        w.quarter_check.setChecked(True)
        w.lockin_section.set_expanded(True)
        w.sweep.section.set_expanded(True)
        _APP.processEvents()
        column = max(column, w.control_scroll_area.widget().minimumSizeHint().width())
        seen = set()
        self.assertTrue(w.sweep.start())
        while w.busy():
            _APP.processEvents()
            seen.add(tuple(w.main_splitter.sizes()))
            self.assertLessEqual(left.minimumSizeHint().width(), hint)
            self.assertLessEqual(w.control_scroll_area.widget().minimumSizeHint().width(),
                                 column)
            time.sleep(0.002)
        _APP.processEvents()
        self.assertIn("a_long_folder_name_without_any_spaces_", w.status_label.text())
        self.assertIn("Saved:", w.status_label.text())
        self.assertIn(str(long_dir), w.status_label.toolTip())    # full text
        self.assertEqual(seen | {tuple(w.main_splitter.sizes())}, {tuple(sizes)})
        self.assertLessEqual(left.minimumSizeHint().width(), hint)

    def test_wrapping_label(self):
        label = style.WrappingLabel("Saved: C:\\Lab_Py\\data\\lockin_odmr_20261222.h5",
                                    "What it shows.")
        self.assertEqual(label.text(), "Saved: C:\\Lab_Py\\data\\lockin_odmr_20261222.h5")
        self.assertLessEqual(label.minimumSizeHint().width(), style.WRAPPING_LABEL_MIN_WIDTH)
        self.assertLessEqual(label.sizeHint().width(), style.WRAPPING_LABEL_MIN_WIDTH)
        self.assertEqual(label.toolTip(), "What it shows.\n\nSaved: C:\\Lab_Py\\data\\"
                                          "lockin_odmr_20261222.h5")
        label.setToolTip("Other.")
        self.assertTrue(label.toolTip().startswith("Other.\n\nSaved:"))


if __name__ == "__main__":
    unittest.main()
