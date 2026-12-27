"""Lock-in Camera window presets (sim): save / load the window's settings.

Round trip, settings from a sweep .h5 and a burst .json, refusals (nothing
applied), missing / unknown keys logged, _last.json on close and open,
loading blocked during a burst / sweep, the user's reference stopped after
a question, nothing sent to the hardware, and the two example presets in
config/lockin_presets/ (written by the save code path: run this file with
NV_CONTROL_WRITE_EXAMPLE_PRESETS=1 to regenerate them).
"""

import copy
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from PyQt6.QtCore import QCoreApplication, QEvent
from PyQt6.QtWidgets import QApplication, QMessageBox

_APP = QApplication.instance() or QApplication(sys.argv[:1])

from framework import lockin_preset as lp  # noqa: E402
from framework import mw_chop as chop  # noqa: E402
from framework import pulse_streamer_use  # noqa: E402
from gui import close_confirmation  # noqa: E402
from gui import lockin_camera_window as lcw  # noqa: E402
from gui.lockin_camera_window import LockInCameraWindow  # noqa: E402
from hardware.lockin_camera.sim_lockin_camera import SimLockInCamera  # noqa: E402
from hardware.microwave.sim_microwave import SimMicrowave  # noqa: E402
from hardware.pulse_streamer.sim_pulse_streamer import SimPulseStreamer  # noqa: E402

REF, START, MW, LASER = 4, 0, 2, 1
CHANNELS = {"lockInReference": REF, "lockInStartTrigger": START, "MW": MW,
            "greenLaser": LASER, "flipMF_X": 6}
ANALOG = {"aomPower": 1, "fmModulation": 0}
SMALL = (24, 20)
SENSOR = (542, 512)
EXAMPLE_DIR = Path(__file__).resolve().parent.parent / "config" / "lockin_presets"
WRITE_EXAMPLES_ENV = "NV_CONTROL_WRITE_EXAMPLE_PRESETS"
VOLATILE = ("saved", "app_commit")


def _wait(predicate, timeout_s=20.0):
    end = time.monotonic() + timeout_s
    while not predicate() and time.monotonic() < end:
        _APP.processEvents()
        time.sleep(0.002)
    _APP.processEvents()
    return predicate()


class _Case(unittest.TestCase):
    shape = SMALL
    channels = CHANNELS
    analog = ANALOG
    preset_directory = None    # None: no _last.json (as tests and scripts)

    def setUp(self):
        pulse_streamer_use.reset()
        self._dir = tempfile.TemporaryDirectory()
        self.dir = Path(self._dir.name)
        self.mw = SimMicrowave()
        self.mw.connect()
        self.pulse = SimPulseStreamer(channel_map=self.channels)
        self.pulse.connect()
        self.camera = SimLockInCamera(pulse_streamer=self.pulse, channel_map=self.channels,
                                      shape=self.shape, microwave=self.mw)
        self.camera.connect()
        self.configures = []
        configure = self.camera.configure

        def counting(settings, context=None):
            self.configures.append(context)
            return configure(settings, context=context)
        self.camera.configure = counting
        self.windows = []
        self.window = self.make_window()

    def make_window(self, preset_directory="default", quick=True):
        hardware = {"lockin_camera": self.camera, "pulse_streamer": self.pulse,
                    "microwave": self.mw, "channels": dict(self.channels),
                    "analog_channels": dict(self.analog)}
        directory = self.preset_directory if preset_directory == "default" else preset_directory
        w = LockInCameraWindow(hardware, data_directory=self.dir / "data",
                               preset_directory=directory)
        w.loop_sleep = lambda s: None
        if not quick:            # keep what the window restored
            self.windows.append(w)
            return w
        w.settle_spin.setValue(0)
        w.frames_spin.setValue(4)
        w.timeout_spin.setValue(2.0)
        w.sweep.settle_spin.setValue(0)
        self.windows.append(w)
        return w

    def tearDown(self):
        for window in self.windows:
            _wait(lambda w=window: not w.busy())
            close_confirmation.close_without_confirmation(window)
            window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        pulse_streamer_use.reset()
        self._dir.cleanup()

    def _done(self, window=None):
        w = window or self.window
        self.assertTrue(_wait(lambda: not w.busy(), 60))

    def change_settings(self, w):
        """A recognisable set of non-default values."""
        w.reference_combo.setCurrentText("External")
        w.frequency_spin.setValue(2000.0)
        w.deviation_spin.setValue(3)
        w.time_shift_spin.setValue(12.5)
        w.n_periods_spin.setValue(20)
        w.blank_spin.setValue(2)
        w.frames_spin.setValue(10)
        w.sensitivity_spin.setValue(0.2)
        w.coupling_combo.setCurrentText("DC")
        w.led_frequency_spin.setValue(1990.0)
        w.led_offset_spin.setValue(30.0)
        w.mw_chop_check.setChecked(True)
        w.set_mw_mode(chop.MODE_FM)
        w.fm_deviation_spin.setValue(5.0)
        w.fm_amplitude_spin.setValue(0.8)
        w.mw_phase_combo.setCurrentIndex(1)
        w.mw_power_spin.setValue(-7.5)
        w.mw_frequency_spin.setValue(2.8705)
        s = w.sweep
        s.start_spin.setValue(2.85)
        s.stop_spin.setValue(2.89)
        s.points_spin.setValue(7)
        s.sweeps_spin.setValue(2)
        s.theta_combo.setCurrentIndex(1)
        s.theta_spin.setValue(-43.5)
        s.set_roi((2, 3, 12, 15))

    def preset_file(self, groups, name="p.json", **header):
        preset = lp.make_preset(groups)
        preset.update(header)
        path = self.dir / name
        path.write_text(json.dumps(preset), encoding="utf-8")
        return path

    def assert_refused(self, path, text, window=None):
        w = window or self.window
        before = w.presets.collect()
        with patch.object(QMessageBox, "critical") as box:
            self.assertFalse(w.presets.load_from(path))
        self.assertIn(text, box.call_args[0][2])
        self.assertEqual(w.presets.collect(), before)       # nothing applied


class RoundTripTests(_Case):

    def test_save_then_load_gives_identical_settings(self):
        w = self.window
        self.change_settings(w)
        saved = w.presets.collect()
        path = self.dir / "round.json"
        preset = w.presets.save_to(path, name="round trip", notes="test")
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["schema"], "nvcontrol.lockin_preset")
        self.assertEqual(data["version"], 1)
        self.assertEqual(data["name"], "round trip")
        self.assertEqual(list(data)[:6], list(lp.HEADER_KEYS))
        self.assertEqual(data, json.loads(json.dumps(preset)))
        self.assertIn("  \"reference\": {", path.read_text(encoding="utf-8"))  # indent 2
        self.assertEqual(data["reference"]["f_ref_hz"], 2000.0)
        self.assertEqual(data["mw_modulation"]["fm_deviation_mhz"], 5.0)
        # Nothing from setupInfo.json.
        text = path.read_text(encoding="utf-8")
        for word in ("channel", "address", "ipAddress", "lockInReference"):
            self.assertNotIn(word, text)
        other = self.make_window()
        self.assertNotEqual(other.presets.collect(), saved)
        self.assertTrue(other.presets.load_from(path))
        self.assertEqual(other.presets.collect(), saved)
        self.assertEqual(other.presets.recent[0], str(path.resolve()))

    def test_apply_sends_nothing_to_the_hardware(self):
        w = self.window
        self.change_settings(w)
        path = self.dir / "p.json"
        w.presets.save_to(path)
        other = self.make_window()
        self.mw.modulation_commands.clear()
        self.assertTrue(other.presets.load_from(path))
        self.assertEqual(self.mw.modulation_commands, [])
        self.assertFalse(self.mw.rf_enabled)
        self.assertIsNone(self.pulse.loop)
        self.assertEqual(self.configures, [])

    def test_change_summary_and_missing_unknown_keys_logged(self):
        w = self.window
        path = self.preset_file({"camera": {"n_periods": 33, "mystery": 1}},
                                extra_group={"x": 1})
        with self.assertLogs("gui.lockin_presets", level="INFO") as logs:
            self.assertTrue(w.presets.load_from(path))
        text = "\n".join(logs.output)
        self.assertIn("camera.n_periods: 10 → 33", text)
        self.assertIn("kept as they were: ", text)
        self.assertIn("reference.f_ref_hz", text)            # a missing key
        self.assertRegex(text, r"WARNING:.*Unknown keys in p.json, ignored: "
                               r"camera.mystery, extra_group.x")
        self.assertEqual(w.n_periods_spin.value(), 33)

    def test_rounding_to_control_precision_is_logged(self):
        w = self.window
        path = self.preset_file({"camera": {"sensitivity": 0.12345}})
        with self.assertLogs("gui.lockin_presets", level="WARNING") as logs:
            self.assertTrue(w.presets.load_from(path))
        self.assertIn("camera.sensitivity: 0.12345 → 0.123", "\n".join(logs.output))

    def test_background_stale_rule_after_load(self):
        w = self.window
        self.assertTrue(w.take_background())
        self._done()
        self.assertIsNone(w.background_problem())
        path = self.preset_file({"camera": {"sensitivity": 0.5}})
        with self.assertLogs("gui.lockin_presets", level="INFO") as logs:
            self.assertTrue(w.presets.load_from(path))
        self.assertIn("Background after loading settings: Background stale: sensitivity",
                      "\n".join(logs.output))


class RefusalTests(_Case):

    def test_out_of_range(self):
        path = self.preset_file({"camera": {"burst_frames": 1000, "n_periods": 20}})
        self.assert_refused(path, "camera.burst_frames = 1000: must be 4-900.")
        self.assertEqual(self.window.n_periods_spin.value(), 10)

    def test_wrong_type_and_choice(self):
        self.assert_refused(self.preset_file({"camera": {"coupling": "XY"}}),
                            "camera.coupling = 'XY': must be one of ['AC', 'DC']")
        self.assert_refused(self.preset_file({"camera": {"led": {"enabled": "yes"}}}),
                            "camera.led.enabled = 'yes': must be true or false")
        self.assert_refused(self.preset_file({"camera": {"burst_frames": 11}}),
                            "Frames per burst must be even")

    def test_fm_limit_at_sweep_frequencies(self):
        path = self.preset_file({"mw_modulation": {"mode": "fm", "fm_deviation_mhz": 17.0},
                                 "sweep": {"start_ghz": 2.82, "stop_ghz": 2.92}})
        self.assert_refused(path, "SG386 limit of 16 MHz")
        path = self.preset_file({"mw_modulation": {"mode": "fm", "fm_deviation_mhz": 8.061,
                                                   "fm_amplitude_v": 0.0}})
        self.assert_refused(path, "V_fm")

    def test_quarter_period_offset_checked(self):
        path = self.preset_file({"triggering": {"quarter_period": True,
                                                "start_trigger_offset_us": 0.0}})
        self.assert_refused(path, "Quarter-period triggering: Start-trigger rising edge")

    def test_roi_outside_the_image(self):
        path = self.preset_file({"analysis": {"roi_px": [0, 0, 30, 10]}})
        self.assert_refused(path, "analysis.roi_px = [0, 0, 30, 10]: is outside the 20 × 24 image")

    def test_newer_version_and_other_schema(self):
        path = self.preset_file({"camera": {"n_periods": 33}}, version=2)
        self.assert_refused(path, "Preset version 2 is newer than this app supports")
        path = self.preset_file({}, name="x.json", schema="something.else")
        self.assert_refused(path, "Not a lock-in preset")

    def test_not_json(self):
        path = self.dir / "broken.json"
        path.write_text("{not json", encoding="utf-8")
        self.assert_refused(path, "Can't read broken.json")


class MissingHardwareTests(_Case):
    channels = {k: v for k, v in CHANNELS.items() if k != "lockInStartTrigger"}
    analog = {"aomPower": 1}

    def test_fm_without_fmmodulation_channel(self):
        path = self.preset_file({"mw_modulation": {"mode": "fm"}})
        self.assert_refused(path, 'MW FM: No "fmModulation" analog channel')

    def test_quarter_period_without_start_trigger(self):
        path = self.preset_file({"triggering": {"quarter_period": True}})
        self.assert_refused(path, "Quarter-period triggering: Quarter-period triggering needs "
                                  "a 'lockInStartTrigger'")


class FromRunTests(_Case):

    def test_settings_from_a_sweep_h5(self):
        w = self.window
        w.reference_combo.setCurrentText("External")
        w.n_periods_spin.setValue(12)
        s = w.sweep
        s.start_spin.setValue(2.861)
        s.stop_spin.setValue(2.881)
        s.points_spin.setValue(4)
        s.theta_combo.setCurrentIndex(1)
        s.theta_spin.setValue(25.0)
        s.set_roi((1, 2, 11, 13))
        w.mw_chop_check.setChecked(True)
        w.set_mw_mode(chop.MODE_FM)
        self.assertTrue(s.start())
        self.assertTrue(_wait(lambda: not s.running(), 60))
        self._done()
        expected = w.presets.collect()
        h5 = s.saved_paths[0]
        other = self.make_window()
        with self.assertLogs("gui.lockin_presets", level="INFO") as logs:
            self.assertTrue(other.presets.load_from(h5))
        self.assertIn(f"loaded from {h5} (lock-in ODMR sweep)", "\n".join(logs.output))
        got = lp.flatten(other.presets.collect())
        want = lp.flatten(expected)
        for key in ("reference.source", "reference.f_ref_hz", "camera.n_periods",
                    "camera.burst_frames", "mw_modulation.enabled", "mw_modulation.mode",
                    "mw_modulation.fm_deviation_mhz", "mw_modulation.mw_power_dbm",
                    "sweep.start_ghz", "sweep.stop_ghz", "sweep.points", "sweep.sweeps",
                    "analysis.theta_mode", "analysis.theta_deg", "analysis.roi_px",
                    "analysis.roi_enabled"):
            self.assertEqual(got[key], want[key], key)
        # The .json sidecar gives the same.
        third = self.make_window()
        self.assertTrue(third.presets.load_from(s.saved_paths[1]))
        self.assertEqual(lp.flatten(third.presets.collect()), got)

    def test_settings_from_a_burst_json(self):
        w = self.window
        w.reference_combo.setCurrentText("External")
        w.frames_spin.setValue(6)
        w.sensitivity_spin.setValue(0.3)
        w.mw_chop_check.setChecked(True)
        self.assertTrue(w.start_burst())
        self._done()
        expected = lp.flatten(w.presets.collect())
        w.save_frames_check.setChecked(False)
        _tif, sidecar = w.save_burst()[:2]
        other = self.make_window()
        with self.assertLogs("gui.lockin_presets", level="INFO") as logs:
            self.assertTrue(other.presets.load_from(sidecar))
        self.assertIn("(burst)", "\n".join(logs.output))
        got = lp.flatten(other.presets.collect())
        for key in ("reference.source", "reference.f_ref_hz", "camera.burst_frames",
                    "camera.sensitivity", "camera.coupling", "mw_modulation.enabled",
                    "mw_modulation.mode", "mw_modulation.mw_frequency_ghz",
                    "triggering.recording_trigger"):
            self.assertEqual(got[key], expected[key], key)


class LastFileTests(_Case):

    def setUp(self):
        self.preset_directory = tempfile.mkdtemp(prefix="lockin_presets_")
        super().setUp()

    def test_written_on_close_and_restored_on_open(self):
        w = self.window
        self.change_settings(w)
        saved = w.presets.collect()
        close_confirmation.close_without_confirmation(w)
        last = Path(self.preset_directory) / "_last.json"
        self.assertTrue(last.exists())
        self.assertEqual(json.loads(last.read_text(encoding="utf-8"))["schema"], lp.SCHEMA)
        with self.assertLogs("gui.lockin_presets", level="INFO") as logs:
            other = self.make_window(quick=False)
        self.assertIn(f"restored from {last}", "\n".join(logs.output))
        self.assertEqual(other.presets.collect(), saved)

    def test_invalid_last_file_means_defaults(self):
        last = Path(self.preset_directory) / "_last.json"
        last.write_text("{broken", encoding="utf-8")
        defaults = self.window.presets.collect()
        with self.assertLogs("gui.lockin_presets", level="WARNING") as logs:
            other = self.make_window()
        self.assertIn("starts with the defaults", "\n".join(logs.output))
        self.assertEqual(other.presets.collect(), defaults)

    def test_without_a_folder_nothing_is_written(self):
        w = self.make_window(preset_directory=None)
        close_confirmation.close_without_confirmation(w)
        self.assertFalse((lp.default_directory() / "_last.json").exists()
                         and lp.default_directory() == lp.DEFAULT_DIRECTORY)


class BlockingTests(_Case):

    def test_blocked_during_a_burst_and_a_sweep(self):
        w = self.window
        path = self.preset_file({"camera": {"n_periods": 33}})
        self.assertTrue(w.presets.load_button.isEnabled())
        w.settle_spin.setValue(1.0)                        # a slow burst
        w.reference_combo.setCurrentText("External")
        self.assertTrue(w.start_burst())
        self.assertFalse(w.presets.load_button.isEnabled())
        self.assertFalse(w.presets.recent_button.isEnabled())
        self.assertIn("Not while a burst is running", w.presets.load_button.toolTip())
        with patch.object(QMessageBox, "critical"):
            self.assertFalse(w.presets.load_from(path))
        self._done()
        self.assertTrue(w.presets.load_button.isEnabled())
        s = w.sweep
        s.points_spin.setValue(41)
        s.settle_spin.setValue(50)
        s.sleep = time.sleep
        w.settle_spin.setValue(0)
        self.assertTrue(s.start())
        self.assertFalse(w.presets.load_button.isEnabled())
        self.assertIn("sweep is running", w.presets.load_button.toolTip())
        with patch.object(QMessageBox, "critical"):
            self.assertFalse(w.presets.load_from(path))
        s.toggle()
        self.assertTrue(_wait(lambda: not s.running(), 30))
        self._done()
        self.assertEqual(w.n_periods_spin.value(), 10)

    def test_own_reference_stopped_after_question(self):
        w = self.window
        path = self.preset_file({"camera": {"n_periods": 33}})
        w.reference_combo.setCurrentText("External")
        self.assertTrue(w.start_reference())
        self.assertTrue(w.presets.load_button.isEnabled())
        with patch.object(QMessageBox, "question",
                          return_value=QMessageBox.StandardButton.Cancel):
            self.assertFalse(w.presets.load_from(path))
        self.assertIsNotNone(self.pulse.loop)
        self.assertEqual(w.n_periods_spin.value(), 10)
        with patch.object(QMessageBox, "question",
                          return_value=QMessageBox.StandardButton.Yes):
            self.assertTrue(w.presets.load_from(path))
        self.assertIsNone(self.pulse.loop)                 # stopped and left stopped
        self.assertFalse(w.reference_loop_button.isChecked())
        self.assertEqual(w.n_periods_spin.value(), 33)


class DialogTests(_Case):

    def test_save_dialog_default_name_overwrite_and_details(self):
        from PyQt6.QtWidgets import QDialog, QFileDialog
        from gui import lockin_presets as gp

        w = self.window
        w.presets.directory = self.dir / "presets"
        names = []

        def fake_save(parent, title, default, filters, options=None):
            names.append(Path(default).name)
            return str(self.dir / "presets" / "mine.json"), filters
        with patch.object(QFileDialog, "getSaveFileName", fake_save), \
                patch.object(gp.PresetDetailsDialog, "exec",
                             return_value=QDialog.DialogCode.Accepted), \
                patch.object(gp.PresetDetailsDialog, "values", return_value=("n", "notes")):
            self.assertIsNotNone(w.presets.save_dialog())
            self.assertRegex(names[0], r"^lockin_off_\d{8}_\d{4}\.json$")
            data = json.loads((self.dir / "presets" / "mine.json").read_text(encoding="utf-8"))
            self.assertEqual((data["name"], data["notes"]), ("n", "notes"))
            with patch.object(QMessageBox, "question",
                              return_value=QMessageBox.StandardButton.Cancel) as ask:
                self.assertIsNone(w.presets.save_dialog())     # exists: asked, cancelled
            self.assertIn("Overwrite", ask.call_args[0][2])
        self.assertEqual(len(w.presets.recent), 1)

    def test_tooltips(self):
        p = self.window.presets
        for widget in (p.save_button, p.load_button, p.recent_button):
            self.assertTrue(widget.toolTip())


class ExamplePresetTests(_Case):
    shape = SENSOR

    EXAMPLES = {
        "chop_quarter_period.json": dict(
            mode=chop.MODE_CHOP, sweeps=3, name="MW chop, quarter-period triggering",
            notes="External 1037.0002 Hz (quarter-period, N 8, t_off 60 µs, recording "
                  "trigger FI3), 50 periods per frame, 40 frames, sensitivity 1.0, DC, LED "
                  "off, MW on/off chop at phase 0°, θ −43.5°, ROI [115, 256, 320, 451], "
                  "sweep 2.845-2.900 GHz, 56 points × 3 sweeps."),
        "fm_two_slopes.json": dict(
            mode=chop.MODE_FM, sweeps=1, name="FM between two slopes, quarter-period",
            notes="As chop_quarter_period.json, but the MW alternates between f ± 8.061 MHz "
                  "(A0 ±1.0 V into the SG386's MOD IN): the signal is S(f + dev) − "
                  "S(f − dev). Sweep 2.845-2.900 GHz, 56 points × 1 sweep."),
    }

    def build(self, w, mode, sweeps):
        flat = {
            "triggering.quarter_period": True,
            "reference.source": "External", "reference.input": "FI2",
            "reference.f_ref_hz": 1037.0002, "reference.expected_deviation_percent": 2,
            "reference.time_shift_us": 0.0,
            "triggering.start_trigger_divider": 8, "triggering.start_trigger_offset_us": 60.0,
            "triggering.recording_trigger": "FI3",
            "camera.n_periods": 50, "camera.burst_frames": 40, "camera.sensitivity": 1.0,
            "camera.coupling": "DC", "camera.led.enabled": False,
            "camera.fetch_timeout_s": 10.0, "camera.settle_s": 2.5, "camera.blank_periods": 0,
            "mw_modulation.enabled": True, "mw_modulation.mode": mode,
            "mw_modulation.phase_deg": 0, "mw_modulation.fm_deviation_mhz": 8.061,
            "mw_modulation.fm_amplitude_v": 1.0, "mw_modulation.mw_power_dbm": -10.0,
            "mw_modulation.mw_frequency_ghz": 2.871354,
            "sweep.start_ghz": 2.845, "sweep.stop_ghz": 2.9, "sweep.points": 56,
            "sweep.sweeps": sweeps, "sweep.dense": False, "sweep.settle_ms": 50,
            "sweep.background_every": 0,
            "analysis.theta_mode": "manual", "analysis.theta_deg": -43.5,
            "analysis.roi_px": [115, 256, 320, 451], "analysis.roi_enabled": True,
        }
        self.assertIsNone(w.presets.problem(flat))
        w.presets.apply(flat)

    def test_examples_are_what_the_save_path_writes_and_load(self):
        write = os.environ.get(WRITE_EXAMPLES_ENV) == "1"
        for name, spec in self.EXAMPLES.items():
            with self.subTest(name):
                w = self.make_window(quick=False)    # the window's own defaults
                self.build(w, spec["mode"], spec["sweeps"])
                target = (EXAMPLE_DIR if write else self.dir) / name
                w.presets.save_to(target, name=spec["name"], notes=spec["notes"])
                written = json.loads(target.read_text(encoding="utf-8"))
                # The exact f_ref the loop runs at: 1e9 / 964 320 ns.
                self.assertAlmostEqual(written["reference"]["f_ref_hz"], 1037.0002, places=4)
                self.assertEqual(written["reference"]["f_ref_hz"], 1e9 / 964320)
                self.assertEqual(written["triggering"]["quarter_period"], True)
                self.assertEqual(written["mw_modulation"]["mode"], spec["mode"])
                checked_in = EXAMPLE_DIR / name
                self.assertTrue(checked_in.exists(), checked_in)
                stored = json.loads(checked_in.read_text(encoding="utf-8"))
                for key in VOLATILE:
                    stored.pop(key)
                    written.pop(key)
                self.assertEqual(stored, written)
                # It loads without errors into a fresh window.
                other = self.make_window()
                with patch.object(QMessageBox, "critical") as box:
                    self.assertTrue(other.presets.load_from(checked_in))
                box.assert_not_called()
                self.assertEqual(lp.flatten(other.presets.collect()),
                                 lp.flatten(w.presets.collect()))


if __name__ == "__main__":
    unittest.main()
