"""The Magnet window shows the actual coil state, whoever changed it.

One source of truth: the Magnet object's own cached state (per-axis model
field, commanded current, relay polarity, enabled). Magnet notifies plain
Python listeners after every state change (hardware/magnet/magnet.py);
gui/magnet_state.py::MagnetStateNotifier turns that into a Qt signal, and
MagnetControlWindow only listens to it. Experiments never talk to the
Magnet window.

Covered: updates from an ODMR scan, a Zero Field run, a Zero Field queue,
the post-experiment action and the window's own commands; the lock and
override during an ODMR scan with a field; and the supply/relay command
sequence of an ODMR scan with a field, unchanged from before the listener
existed (golden trace recorded on the previous commit, 38b0ebe).

Real scans on SimCamera/SimMicrowave/SimPulseStreamer with a real Magnet
over simulated supplies. No real hardware is touched.
"""

import json
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from PyQt6.QtWidgets import QApplication, QMessageBox

_APP = QApplication.instance() or QApplication(sys.argv[:1])

from experiments.odmr_experiment import (  # noqa: E402
    FIELD_MODE_CUSTOM,
    VECTOR_ENTRY_DIRECTION,
    ODMRExperiment,
)
from gui.magnet_state import MagnetStateNotifier, coil_state  # noqa: E402
from gui.magnet_window import (  # noqa: E402
    POST_EXPERIMENT_FIELD_ZERO,
    MagnetControlWindow,
)
from gui.main_window import MainWindow  # noqa: E402
from gui.widgets import collapsible_section  # noqa: E402
from tests.test_gui_robustness import _dispose  # noqa: E402
from tests.test_magnetic_field_gui_units import _make_magnet  # noqa: E402
from tests.test_odmr_magnet_field import (  # noqa: E402
    ODMRMagnetFieldTestCase,
    _pump_until,
)

_OK = QMessageBox.StandardButton.Ok

# Recorded on commit 38b0ebe (before the state listener existed) with
# _record_command_trace() and the scan in ODMRCommandSequenceTests: relay
# initialisation and enable (magnet off at the start), the one
# set_vector() for 25 G along [0, 0, 1] (X and Z flip to their negative
# branch), then the post-experiment action (calibrated zero; Z flips back).
_GOLDEN_ODMR_TRACE = [
    ["PS_X", "set_current", [0.0]],
    ["axis_X", "_wait", [0.001, "switch_write_delay_sleep"]],
    ["PS_X", "output_off", []],
    ["PS_Y", "set_current", [0.0]],
    ["axis_Y", "_wait", [0.001, "switch_write_delay_sleep"]],
    ["PS_Y", "output_off", []],
    ["PS_Z", "set_current", [0.0]],
    ["axis_Z", "_wait", [0.001, "switch_write_delay_sleep"]],
    ["PS_Z", "output_off", []],
    ["pulse_streamer", "set_digital_output", [6, False]],
    ["pulse_streamer", "set_digital_output", [7, False]],
    ["pulse_streamer", "set_digital_output", [3, False]],
    ["pulse_streamer", "sync_outputs", []],
    ["PS_X", "output_on", []],
    ["magnet", "_pace_after_write", [True, "X", False]],
    ["PS_Y", "output_on", []],
    ["magnet", "_pace_after_write", [True, "Y", False]],
    ["PS_Z", "output_on", []],
    ["magnet", "_pace_after_write", [True, "Z", False]],
    ["PS_X", "set_current", [0.0]],
    ["axis_X", "_wait", [0.001, "switch_write_delay_sleep"]],
    ["PS_X", "output_off", []],
    ["axis_X", "_wait", [0.001, "discharge_sleep"]],
    ["pulse_streamer", "set_digital_output", [6, True]],
    ["pulse_streamer", "sync_outputs", []],
    ["axis_X", "_wait", [0.001, "relay_settle_sleep"]],
    ["PS_X", "set_current", [0.135802469]],
    ["axis_X", "_wait", [0.001, "switch_write_delay_sleep"]],
    ["PS_X", "output_on", []],
    ["magnet", "_pace_after_write", [True, "X", False]],
    ["PS_Y", "set_current", [0.028571429]],
    ["magnet", "_pace_after_write", [True, "Y", False]],
    ["PS_Z", "set_current", [2.744444444]],
    ["magnet", "_pace_after_write", [True, "Z", False]],
    ["magnet", "_pace_after_write", [False, "X", False]],
    ["magnet", "_pace_after_write", [False, "Y", False]],
    ["PS_Z", "set_current", [0.0]],
    ["axis_Z", "_wait", [0.001, "switch_write_delay_sleep"]],
    ["PS_Z", "output_off", []],
    ["axis_Z", "_wait", [0.001, "discharge_sleep"]],
    ["pulse_streamer", "set_digital_output", [3, True]],
    ["pulse_streamer", "sync_outputs", []],
    ["axis_Z", "_wait", [0.001, "relay_settle_sleep"]],
    ["PS_Z", "set_current", [0.043956044]],
    ["axis_Z", "_wait", [0.001, "switch_write_delay_sleep"]],
    ["PS_Z", "output_on", []],
    ["magnet", "_pace_after_write", [True, "Z", False]],
]


def _slow_down(magnet, delay_s=0.001):
    """Nonzero pacing/discharge/settle delays, so every sleep path runs."""
    magnet.scpi_write_delay_s = delay_s
    for axis in magnet.axes:
        axis.scpi_write_delay_s = delay_s
        axis.discharge_delay_s = delay_s
        axis.settle_delay_s = delay_s


def _record_command_trace(test, magnet, trace):
    """Record every supply write, relay output, sleep and pacing decision.

    Instance attributes only (removed at cleanup); the original methods
    still run, so the recorded sequence is what reaches the devices.
    """
    def wrap(obj, name, label):
        original = getattr(obj, name)

        def wrapper(*args, **kwargs):
            trace.append([label, name, [round(a, 9) if isinstance(a, float) else a
                                        for a in args]])
            return original(*args, **kwargs)

        setattr(obj, name, wrapper)
        test.addCleanup(delattr, obj, name)

    for axis in magnet.axes:
        for name in ("set_current", "output_on", "output_off"):
            wrap(axis.power_supply, name, f"PS_{axis.name}")
        wrap(axis, "_wait", f"axis_{axis.name}")
    wrap(magnet, "_pace_after_write", "magnet")
    pulse_streamer = magnet.pulse_streamer
    pulse_streamer.set_digital_output.side_effect = (
        lambda *a: trace.append(["pulse_streamer", "set_digital_output", list(a)]))
    pulse_streamer.sync_outputs.side_effect = (
        lambda *a: trace.append(["pulse_streamer", "sync_outputs", list(a)]))


def _expected_labels(window, magnet):
    """The vector labels and power-button text the window must show for the
    magnet's current state."""
    axes = coil_state(magnet)["axes"]
    return {
        "vector": tuple(window.field_text(axes[a]["field_mT"]) for a in "xyz"),
        "polarity": tuple(
            f"{a.upper()} coil polarity: "
            f"{window.polarity_text(axes[a]['polarity'])}" for a in "xyz"),
        "power": ("Magnet ON: Turn OFF (de-energize)" if magnet.is_enabled()
                  else "Magnet OFF: Turn ON"),
    }


def _shown_labels(window):
    return {
        "vector": (window.bx_label.text(), window.by_label.text(),
                   window.bz_label.text()),
        "polarity": tuple(window.polarity_labels[a].text() for a in "xyz"),
        "power": window.power_button.text(),
    }


def _snapshot(window):
    """What the window shows right now, plus its lock state."""
    return {
        "vector": (window.bx_label.text(), window.by_label.text(),
                   window.bz_label.text()),
        "locked": not window.apply_button.isEnabled(),
        "power_enabled": window.power_button.isEnabled(),
        "title": window.vector_box.title(),
    }


# =====================================================================
# Magnet: one notification per command, never in the command path
# =====================================================================

class MagnetStateListenerTests(unittest.TestCase):
    def setUp(self):
        self.magnet = _make_magnet()
        self.calls = []
        self.magnet.add_state_listener(
            lambda: self.calls.append(coil_state(self.magnet)))

    def test_one_notification_per_magnet_command(self):
        self.magnet.enable()
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(self.calls[-1]["enabled"])
        self.magnet.set_vector(bx=0.0, by=0.0, bz=2.5)
        self.assertEqual(len(self.calls), 2)
        self.assertAlmostEqual(self.calls[-1]["axes"]["z"]["field_mT"], 2.5)
        self.magnet.electrical_zero()
        self.magnet.disable()
        self.assertEqual(len(self.calls), 4)
        self.assertFalse(self.calls[-1]["enabled"])

    def test_direct_axis_command_notifies_once(self):
        self.magnet.enable()
        self.calls.clear()
        self.magnet.z.set_field(1.0, keep_output_enabled=True)
        self.assertEqual(len(self.calls), 1)
        self.assertAlmostEqual(self.calls[0]["axes"]["z"]["field_mT"], 1.0)

    def test_failed_command_still_notifies_with_unknown_state(self):
        self.magnet.enable()
        self.calls.clear()
        with patch.object(self.magnet.z.power_supply, "set_current",
                          side_effect=OSError("link down")):
            with self.assertRaises(OSError):
                self.magnet.set_vector(bx=0.0, by=0.0, bz=2.5)
        self.assertEqual(len(self.calls), 1)
        self.assertIsNone(self.calls[0]["axes"]["z"]["field_mT"])

    def test_failing_listener_never_breaks_a_command(self):
        def broken():
            raise RuntimeError("display gone")

        self.magnet.add_state_listener(broken)
        self.magnet.enable()
        self.magnet.set_vector(bx=0.0, by=0.0, bz=2.5)
        self.assertAlmostEqual(self.magnet.get_vector()["z"], 2.5)
        self.assertEqual(len(self.calls), 2)

    def test_remove_listener(self):
        notifier = MagnetStateNotifier(self.magnet)
        received = []
        notifier.changed.connect(received.append)
        self.magnet.enable()
        self.assertEqual(len(received), 1)
        notifier.detach()
        self.magnet.disable()
        self.assertEqual(len(received), 1)
        notifier.deleteLater()


# =====================================================================
# Standalone Magnet window
# =====================================================================

class StandaloneMagnetWindowTests(unittest.TestCase):
    def setUp(self):
        self.magnet = _make_magnet()
        self.window = MagnetControlWindow({"magnet": self.magnet})
        self.addCleanup(_dispose, self.window)

    def _assert_shows_magnet(self):
        self.assertEqual(_shown_labels(self.window),
                         _expected_labels(self.window, self.magnet))

    def test_window_own_commands(self):
        w = self.window
        w.toggle_power()
        self.assertTrue(self.magnet.is_enabled())
        self._assert_shows_magnet()
        w.axis_combo.setCurrentText("Y")
        w.field_spin.setValue(-3.0)
        w.apply_field()
        self.assertEqual(w.by_label.text(), "-3.000 G")
        self.assertEqual(w.current_field_label.text(), "-3.000 G")
        self._assert_shows_magnet()
        w.zero_field()
        self._assert_shows_magnet()

    def test_change_from_elsewhere_while_idle(self):
        """A command the window didn't send (another window, a script)."""
        self.magnet.enable()
        self.magnet.set_vector(bx=0.2, by=0.0, bz=-0.4)
        self.assertEqual(self.window.bx_label.text(), "2.000 G")
        self.assertEqual(self.window.bz_label.text(), "-4.000 G")
        self._assert_shows_magnet()

    def test_change_from_a_worker_thread_reaches_the_gui_thread(self):
        self.magnet.enable()
        thread = threading.Thread(
            target=self.magnet.set_vector, kwargs={"bx": 0.0, "by": 0.0, "bz": 1.5})
        thread.start()
        thread.join(10)
        self.assertTrue(_pump_until(lambda: self.window.bz_label.text() == "15.000 G"))
        self._assert_shows_magnet()

    def test_shutdown_disable_is_shown(self):
        self.magnet.enable()
        self.magnet.set_vector(bx=0.0, by=0.0, bz=1.0)
        self.magnet.disable()  # what HardwareManager.shutdown() does first
        self.assertEqual(self.window.power_button.text(), "Magnet OFF: Turn ON")
        self._assert_shows_magnet()


# =====================================================================
# ODMR scan with a field (standalone windows, wired as MainWindow does)
# =====================================================================

class ODMRCommandSequenceTests(ODMRMagnetFieldTestCase):
    """An ODMR scan with 25 G along [0, 0, 1], coils off at the start, then
    the post-experiment action (field zero)."""

    def setUp(self):
        super().setUp()
        _slow_down(self.magnet)
        self.trace = []
        _record_command_trace(self, self.magnet, self.trace)
        self.magnet_window = MagnetControlWindow({"magnet": self.magnet})
        self.addCleanup(_dispose, self.magnet_window)
        self.window.run_started.connect(
            lambda: self.magnet_window.on_experiment_started(
                "ODMR", ODMRExperiment.MAGNET_IS_SWEPT))
        self.window.run_finished.connect(self.magnet_window.on_experiment_finished)
        self.magnet_window.post_experiment_combo.setCurrentText(
            POST_EXPERIMENT_FIELD_ZERO)
        self.group.set_mode(FIELD_MODE_CUSTOM)
        self.group.set_vector_entry(VECTOR_ENTRY_DIRECTION)
        self.group.set_field_direction((0.0, 0.0, 1.0))
        self.group.set_field_magnitude(25.0)
        self.during = []
        self.panel.progress_bar.valueChanged.connect(
            lambda _v: self.during.append(_snapshot(self.magnet_window)))
        self.summary_before = None

    def test_command_sequence_unchanged(self):
        self.magnet_window.show()
        self._run_scan()
        self.assertEqual(json.loads(json.dumps(self.trace)), _GOLDEN_ODMR_TRACE)

    def test_window_shows_the_scan_field_locked_then_post_state(self):
        self.magnet_window.show()
        self.assertEqual(self.magnet_window.power_button.text(), "Magnet OFF: Turn ON")
        self._run_scan()
        self.assertTrue(self.during)
        for shown in self.during:
            self.assertEqual(shown["vector"], ("0.000 G", "0.000 G", "25.000 G"))
            self.assertTrue(shown["locked"])
            self.assertFalse(shown["power_enabled"])
            self.assertEqual(shown["title"],
                             f"{MagnetControlWindow._VECTOR_BOX_TITLE} (live: ODMR)")
        # After: the post-experiment action (calibrated zero), unlocked.
        w = self.magnet_window
        self.assertEqual(_shown_labels(w), _expected_labels(w, self.magnet))
        self.assertEqual((w.bx_label.text(), w.by_label.text(), w.bz_label.text()),
                         ("0.000 G", "0.000 G", "0.000 G"))
        self.assertTrue(w.apply_button.isEnabled())
        self.assertEqual(w.vector_box.title(), MagnetControlWindow._VECTOR_BOX_TITLE)
        self.assertIn("calibrated 0 G", w.status_label.text())

    def test_odmr_field_summary_unchanged(self):
        self._run_scan()
        self.assertEqual(self.panel.field_label.text(),
                         "Field: custom 25 G along [0, 0, 1] = (0, 0, 25) G")

    def test_override_during_the_scan(self):
        w = self.magnet_window
        overridden = []

        def tick(_value):
            if not overridden:
                w.override_check.setChecked(True)
                overridden.append(_snapshot(w))

        self.panel.progress_bar.valueChanged.connect(tick)
        with patch.object(QMessageBox, "warning", return_value=_OK) as warning:
            self._run_scan()
        warning.assert_called_once()
        self.assertEqual(warning.call_args.args[2],
                         "Changing the field will affect your measurement.")
        self.assertTrue(self.during[0]["locked"], "locked before the override")
        self.assertFalse(overridden[0]["locked"])
        self.assertTrue(overridden[0]["power_enabled"])
        self.assertEqual(overridden[0]["vector"], ("0.000 G", "0.000 G", "25.000 G"))
        # Unlocked afterwards, override cleared and hidden.
        self.assertTrue(w.apply_button.isEnabled())
        self.assertFalse(w.override_check.isChecked())
        self.assertTrue(w.override_check.isHidden())
        self.assertFalse(w.lock_label.isVisible())


# =====================================================================
# The real MainWindow (sim): ODMR, Zero Field run and queue, post action
# =====================================================================

class SimMainWindowMagnetDisplayTests(unittest.TestCase):
    def setUp(self):
        collapsible_section.disable_state_persistence()
        self.main = MainWindow(sim=True)
        self.addCleanup(self._close_main)
        self.magnet = self.main.hardware["magnet"]
        self.main.open_magnet_window()
        self.magnet_window = self.main.magnet_window
        self.during = []
        # Connected after the window's own slot, so it sees what was drawn.
        self.main.magnet_state.changed.connect(self._record)
        critical = patch.object(QMessageBox, "critical")
        self.critical = critical.start()
        self.addCleanup(critical.stop)

    def _record(self, _state):
        if self.main._running_experiments:
            self.during.append(_snapshot(self.magnet_window))

    def _close_main(self):
        with patch.object(QMessageBox, "question",
                          return_value=QMessageBox.StandardButton.Yes):
            self.main.close()
        _dispose(self.main)

    def _assert_shows_magnet(self):
        w = self.magnet_window
        self.assertEqual(_shown_labels(w), _expected_labels(w, self.magnet))

    def _wait_idle(self, window):
        self.assertTrue(_pump_until(lambda: not self.main._running_experiments, 60))
        thread = window.worker_thread()
        _pump_until(lambda: thread is None or not thread.isRunning(), 10)
        _APP.processEvents()
        self.critical.assert_not_called()

    def test_magnet_window_uses_the_app_notifier(self):
        self.assertIs(self.magnet_window.magnet_state, self.main.magnet_state)

    def test_odmr_scan_with_field(self):
        self.main.open_odmr_window()
        odmr = self.main.odmr_window
        p = odmr.panel
        p.steps_spin.setValue(3)
        p.avg_spin.setValue(1)
        p.repeat_spin.setValue(1)
        group = p.magnet_field_group
        group.set_mode(FIELD_MODE_CUSTOM)
        group.set_vector_entry(VECTOR_ENTRY_DIRECTION)
        group.set_field_direction((0.0, 0.0, 1.0))
        group.set_field_magnitude(25.0)
        ticks = []
        p.progress_bar.valueChanged.connect(
            lambda _v: ticks.append(_snapshot(self.magnet_window)))
        odmr.toggle_odmr()
        self._wait_idle(odmr)
        self.assertTrue(ticks)
        for shown in ticks:
            self.assertEqual(shown["vector"], ("0.000 G", "0.000 G", "25.000 G"))
            self.assertTrue(shown["locked"])
        self.assertTrue(self.during, "the scan's own command was shown")
        self.assertEqual(self.during[-1]["vector"], ("0.000 G", "0.000 G", "25.000 G"))
        # Post-experiment action (MainWindow's, field zero) is shown.
        self.assertTrue(self.magnet.is_enabled())
        self.assertEqual(self.magnet_window.bz_label.text(), "0.000 G")
        self.assertTrue(self.magnet_window.apply_button.isEnabled())
        self._assert_shows_magnet()

    def _zero_field_window(self, tmp):
        self.main.open_zero_field_window()
        z = self.main.zero_field_window
        z.output_directory = tmp
        z.widget.set_output_directory(tmp)
        f = z.widget
        f.field_axis_combo.setCurrentText("X")
        f.field_start_spin.setValue(-1.0)
        f.field_stop_spin.setValue(1.0)
        f.field_points_spin.setValue(3)
        f.settling_time_spin.setValue(0)
        f.post_flip_settling_spin.setValue(0)
        # Unticking "Save data" opens a one-time modal warning; skip it.
        z._save_off_warning_shown = True
        f.save_data_check.setChecked(False)
        return z

    def _assert_zero_field_sweep_shown(self):
        shown_x = [s["vector"][0] for s in self.during]
        for value in ("-1.000 G", "0.000 G", "1.000 G"):
            self.assertIn(value, shown_x)
        self.assertTrue(all(s["locked"] for s in self.during))
        self.assertTrue(all("(live: Zero Field)" in s["title"] for s in self.during))
        # The experiment's cleanup switched the coils off: shown, unlocked.
        self.assertFalse(self.magnet.is_enabled())
        self.assertEqual(self.magnet_window.power_button.text(), "Magnet OFF: Turn ON")
        self.assertTrue(self.magnet_window.power_button.isEnabled())
        self._assert_shows_magnet()

    def test_zero_field_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            z = self._zero_field_window(tmp)
            z.start_scan()
            self._wait_idle(z)
        self._assert_zero_field_sweep_shown()

    def test_zero_field_queue(self):
        with tempfile.TemporaryDirectory() as tmp:
            z = self._zero_field_window(tmp)
            z.add_to_queue()
            z.add_to_queue()
            z.run_queue()
            self._wait_idle(z)
            self.assertFalse(z.queue_active())
        self._assert_zero_field_sweep_shown()
        # Between the runs the window stayed locked (one experiment).
        self.assertGreaterEqual(
            sum(1 for s in self.during if s["vector"][0] == "-1.000 G"), 2)

    def test_post_experiment_action_is_shown(self):
        self.magnet.enable()
        self.magnet.set_vector(bx=0.0, by=0.3, bz=0.0)
        self.assertEqual(self.magnet_window.by_label.text(), "3.000 G")
        self.main.experiment_started.emit("ODMR", False)
        self.main.experiment_finished.emit()
        self.assertEqual(self.magnet_window.by_label.text(), "0.000 G")
        self._assert_shows_magnet()

    def test_exit_detaches_the_notifier(self):
        notifier = self.main.magnet_state
        self.assertTrue(self.magnet._state_listeners)
        with patch.object(QMessageBox, "question",
                          return_value=QMessageBox.StandardButton.Yes):
            self.main.close()
        self.assertIsNone(notifier.magnet)
        self.assertEqual(self.magnet._state_listeners, [])


if __name__ == "__main__":
    unittest.main()
