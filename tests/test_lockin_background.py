"""Lock-in Camera window: background subtraction, R / phase images, Save burst.

GUI-free maths (framework/lockin_background.py) on synthetic signals, the
saved files (framework/lockin_burst_saving.py), and the window on the
simulated heliCam C4 (with the real camera's LED node limits: amplitude
minimum 1 %): the background is taken with SignalGeneratorModulationMode
Off, never amplitude 0, the LED's DC level kept (the C4's pixel offset depends on the DC light) and
the LED settings restored, subtraction, stale detection, phase colour map,
saving.
"""

import json
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import numpy as np

from PyQt6.QtCore import QCoreApplication, QEvent
from PyQt6.QtWidgets import QApplication, QMessageBox

_APP = QApplication.instance() or QApplication(sys.argv[:1])

from framework import lockin_background as bgmod  # noqa: E402
from framework import lockin_burst_saving as saving  # noqa: E402
from framework import pulse_streamer_use  # noqa: E402
from gui import close_confirmation  # noqa: E402
from gui.lockin_camera_window import PHASE_LEVELS, LockInCameraWindow  # noqa: E402
from hardware.lockin_camera.burst import LockInBurst  # noqa: E402
from hardware.lockin_camera.settings import (  # noqa: E402
    LedSettings, LockInCameraError, LockInSettings, NodeLimits,
)
from hardware.lockin_camera.sim_lockin_camera import SimLockInCamera  # noqa: E402
from hardware.pulse_streamer.sim_pulse_streamer import SimPulseStreamer  # noqa: E402

CHANNELS = {"greenLaser": 1, "MW": 2, "flipMF_X": 6, "lockInReference": 4}
SHAPE = (24, 20)


def _wait(predicate, timeout_s=10.0):
    end = time.monotonic() + timeout_s
    while not predicate() and time.monotonic() < end:
        _APP.processEvents()
        time.sleep(0.005)
    _APP.processEvents()
    return predicate()


def _synthetic(shape=(6, 8), seed=3):
    """Background, and time means with a known R and phase per pixel."""
    rng = np.random.default_rng(seed)
    bg_i = 512 + rng.normal(0, 6, shape)
    bg_q = 512 + rng.normal(0, 6, shape)
    r = np.linspace(1.0, 40.0, shape[0] * shape[1]).reshape(shape)
    phi = np.linspace(-170.0, 170.0, shape[0] * shape[1]).reshape(shape)
    mean_i = bg_i + r * np.cos(np.radians(phi))
    mean_q = bg_q + r * np.sin(np.radians(phi))
    background = bgmod.LockInBackground(bg_i, bg_q, LockInSettings().to_dict(),
                                        datetime(2026, 12, 15, 10, 0, 0), 20)
    return background, mean_i, mean_q, r, phi


class MathsTests(unittest.TestCase):

    def test_subtraction_r_and_phase_of_a_synthetic_signal(self):
        background, mean_i, mean_q, r, phi = _synthetic()
        d_i, d_q = bgmod.subtract(mean_i, mean_q, background)
        np.testing.assert_allclose(d_i, r * np.cos(np.radians(phi)), atol=1e-9)
        np.testing.assert_allclose(d_q, r * np.sin(np.radians(phi)), atol=1e-9)
        np.testing.assert_allclose(
            bgmod.background_image(bgmod.AMPLITUDE_R, mean_i, mean_q, background), r, atol=1e-9)
        np.testing.assert_allclose(
            bgmod.background_image(bgmod.PHASE_DIQ, mean_i, mean_q, background), phi, atol=1e-9)
        np.testing.assert_allclose(
            bgmod.background_image(bgmod.I_MINUS_BACKGROUND, mean_i, mean_q, background), d_i)
        np.testing.assert_allclose(
            bgmod.background_image(bgmod.Q_MINUS_BACKGROUND, mean_i, mean_q, background), d_q)

    def test_background_is_the_time_mean_of_a_burst(self):
        rng = np.random.default_rng(0)
        i = rng.integers(400, 600, (10, 4, 5)).astype(np.uint16)
        q = rng.integers(400, 600, (10, 4, 5)).astype(np.uint16)
        background = bgmod.background_from(i, q, LockInSettings())
        np.testing.assert_allclose(background.mean_i, i.mean(axis=0))
        np.testing.assert_allclose(background.mean_q, q.mean(axis=0))
        self.assertEqual(background.frames, 10)
        self.assertEqual(background.mean_i.dtype, np.float64)

    def test_shape_mismatch_is_refused(self):
        background, mean_i, mean_q, *_ = _synthetic()
        with self.assertRaises(ValueError):
            bgmod.subtract(mean_i[:-1], mean_q[:-1], background)

    def test_r_statistics_over_finite_pixels(self):
        r = np.arange(101, dtype=float)
        stats = bgmod.r_statistics(np.append(r, [np.nan, np.inf]))
        self.assertAlmostEqual(stats["mean"], 50.0)
        self.assertEqual(stats["pixels"], 101)
        self.assertAlmostEqual(stats["percentiles"][5.0], 5.0)
        self.assertAlmostEqual(stats["percentiles"][50.0], 50.0)
        self.assertAlmostEqual(stats["percentiles"][95.0], 95.0)
        self.assertIsNone(bgmod.r_statistics(np.array([np.nan])))
        self.assertIn("mean 50.00", bgmod.r_statistics_text(stats))

    def test_background_led_keeps_the_dc_level_and_drops_the_modulation(self):
        led = LedSettings(enabled=True, frequency_hz=1027.0, amplitude_percent=10.0,
                          offset_percent=25.0)
        bg = bgmod.background_led(led)
        self.assertTrue(bg.enabled)
        self.assertFalse(bg.modulation)                 # ModulationMode Off ...
        self.assertEqual(bg.amplitude_percent, 10.0)    # ... amplitude left alone
        self.assertEqual(bg.offset_percent, 25.0)
        self.assertEqual(bg.frequency_hz, 1027.0)
        self.assertEqual(bgmod.background_led(LedSettings(enabled=False)),
                         LedSettings(enabled=False))
        self.assertEqual(bgmod.led_dc_level(LockInSettings(led=led)), 25.0)
        self.assertIsNone(bgmod.led_dc_level(LockInSettings()))
        self.assertIn("LED DC 25 %", bgmod.settings_text(LockInSettings(led=bg)))
        self.assertIn("LED off", bgmod.settings_text(LockInSettings()))

    def test_mismatch_lists_the_lock_in_settings_that_differ(self):
        base = LockInSettings()
        self.assertEqual(bgmod.mismatch(base.to_dict(), base), [])
        for change, name in ((dict(reference_frequency_hz=1100.0), "frequency"),
                             (dict(n_periods=20), "periods/frame"),
                             (dict(sensitivity=0.1), "sensitivity"),
                             (dict(coupling="DC"), "coupling"),
                             (dict(reference_source="External"), "reference"),
                             (dict(burst_frames=60), "frames")):
            self.assertIn(name, bgmod.mismatch(base.to_dict(), replace(base, **change)), change)
        # Not part of the comparison: timeout, settle, blank periods, and the
        # LED's modulation (amplitude, frequency).
        same = replace(base, fetch_timeout_s=3.0, settle_s=0.0, blank_periods=2)
        self.assertEqual(bgmod.mismatch(base.to_dict(), same), [])
        led = LedSettings(enabled=True, offset_percent=20.0, amplitude_percent=10.0,
                          frequency_hz=1027.0)
        lit = replace(base, led=led)
        self.assertEqual(bgmod.mismatch(replace(base, led=bgmod.background_led(led)).to_dict(),
                                        replace(lit, led=replace(led, frequency_hz=1037.0))), [])
        # The LED's DC level is compared: on/off and offset (pixel offset
        # depends on the DC light).
        self.assertEqual(bgmod.mismatch(base.to_dict(), lit), ["LED DC level"])
        self.assertEqual(bgmod.mismatch(lit.to_dict(),
                                        replace(lit, led=replace(led, offset_percent=30.0))),
                         ["LED DC level"])
        # Input and deviation count only with an External reference.
        self.assertEqual(bgmod.mismatch(base.to_dict(), replace(base, reference_input="FI3")), [])
        external = replace(base, reference_source="External")
        self.assertEqual(bgmod.mismatch(external.to_dict(),
                                        replace(external, reference_input="FI3")),
                         ["reference input"])
        self.assertEqual(bgmod.mismatch(external.to_dict(),
                                        replace(external, expected_deviation_percent=5)),
                         ["deviation"])


def _burst(frames=6, shape=(4, 5), seed=1):
    rng = np.random.default_rng(seed)
    i = rng.integers(0, 1024, (frames, *shape)).astype(np.uint16)
    q = rng.integers(0, 1024, (frames, *shape)).astype(np.uint16)
    read_back = {"reference_frequency_hz": 1037.0, "reference_frequency_kind": "exact",
                 "temperatures_c": {"Mainboard": 41.0}}
    return LockInBurst(i=i, q=q, acquire_s=0.12, read_back=read_back,
                       part_layout={"part_count": 2 * frames})


class SavingTests(unittest.TestCase):

    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.directory = Path(self._dir.name)

    def tearDown(self):
        self._dir.cleanup()

    def test_pages_and_json_with_background(self):
        burst = _burst()
        settings = LockInSettings(led=LedSettings(enabled=True, frequency_hz=1030.0))
        background = bgmod.background_from(burst.i[::-1] // 2, burst.q[::-1] // 2,
                                           settings.with_led(modulation=False),
                                           when=datetime(2026, 12, 15, 9, 0, 0))
        when = datetime(2026, 12, 15, 10, 11, 12)
        paths = saving.save_burst(self.directory, burst, settings, background=background,
                                  camera_identity={"serial": "sim"}, when=when)
        tif, js = paths
        self.assertEqual(tif.name, "c4_burst_20261215_101112.tif")
        meta = json.loads(js.read_text(encoding="utf-8"))
        for key in saving.JSON_FIELDS:
            self.assertIn(key, meta)
        self.assertEqual(meta["pages"], ["I_mean", "Q_mean", "I_bg", "Q_bg",
                                         "dI", "dQ", "R", "phase"])
        pages = saving.read_pages(tif)
        self.assertEqual(len(pages), 8)
        self.assertTrue(all(p.dtype == np.float32 for p in pages))
        mean_i, mean_q = burst.i.mean(axis=0), burst.q.mean(axis=0)
        d_i, d_q = mean_i - background.mean_i, mean_q - background.mean_q
        expected = [mean_i, mean_q, background.mean_i, background.mean_q, d_i, d_q,
                    np.hypot(d_i, d_q), np.degrees(np.arctan2(d_q, d_i))]
        for name, page, want in zip(meta["pages"], pages, expected):
            np.testing.assert_allclose(page, want, rtol=1e-6, atol=1e-4, err_msg=name)
        self.assertEqual(meta["frame_count"], 6)
        self.assertEqual(meta["shape"], [4, 5])
        self.assertEqual(meta["lockin_settings"]["reference_frequency_hz"], 1037.0)
        self.assertTrue(meta["led_settings"]["enabled"])
        self.assertEqual(meta["led_settings"]["frequency_hz"], 1030.0)
        self.assertEqual(meta["read_back"]["reference_frequency_kind"], "exact")
        self.assertEqual(meta["temperatures_c"], {"Mainboard": 41.0})
        self.assertEqual(meta["background"]["timestamp"], "2026-12-15T09:00:00.000")
        self.assertTrue(meta["background"]["settings"]["led"]["enabled"])
        self.assertFalse(meta["background"]["settings"]["led"]["modulation"])
        self.assertIn("ModulationMode Off", meta["background"]["led"])
        self.assertTrue(meta["background_used"])
        self.assertIsNotNone(meta["r_statistics"])
        self.assertFalse(meta["frames_saved"])
        self.assertEqual(meta["camera"], {"serial": "sim"})

    def test_without_background_and_with_all_frames(self):
        burst = _burst()
        when = datetime(2026, 12, 15, 10, 11, 12)
        first = saving.save_burst(self.directory, burst, LockInSettings(), when=when,
                                  background_note="none taken", save_frames=True)
        self.assertEqual(len(first), 4)
        meta = json.loads(first[1].read_text(encoding="utf-8"))
        self.assertEqual(meta["pages"], ["I_mean", "Q_mean"])
        self.assertEqual(len(saving.read_pages(first[0])), 2)
        self.assertIsNone(meta["background"])
        self.assertFalse(meta["background_used"])
        self.assertEqual(meta["background_note"], "none taken")
        self.assertIsNone(meta["r_statistics"])
        self.assertEqual(meta["frame_files"], ["c4_burst_20261215_101112_I_frames.tif",
                                               "c4_burst_20261215_101112_Q_frames.tif"])
        i_pages = saving.read_pages(first[2])
        q_pages = saving.read_pages(first[3])
        self.assertEqual(len(i_pages), 6)
        np.testing.assert_array_equal(np.stack(i_pages), burst.i)
        np.testing.assert_array_equal(np.stack(q_pages), burst.q)
        # Same second again: a new name, nothing overwritten.
        second = saving.save_burst(self.directory, burst, LockInSettings(), when=when)
        self.assertEqual(second[0].name, "c4_burst_20261215_101112_2.tif")


class WindowTests(unittest.TestCase):

    def setUp(self):
        pulse_streamer_use.reset()
        self._dir = tempfile.TemporaryDirectory()
        self.pulse = SimPulseStreamer(channel_map=CHANNELS)
        self.pulse.connect()
        self.camera = SimLockInCamera(pulse_streamer=self.pulse, channel_map=CHANNELS,
                                      shape=SHAPE)
        self.camera.connect()
        self.configured = []
        self.set_leds = []
        configure, set_led = self.camera.configure, self.camera.set_led
        self.camera.configure = lambda s, **kw: (self.configured.append(s),
                                                 configure(s, **kw))[1]
        self.camera.set_led = lambda led: (self.set_leds.append(led), set_led(led))[1]
        hardware = {"lockin_camera": self.camera, "pulse_streamer": self.pulse,
                    "channels": CHANNELS}
        self.window = LockInCameraWindow(hardware, data_directory=self._dir.name)
        self.window.settle_spin.setValue(0)
        self.window.show()

    def tearDown(self):
        window = self.window
        _wait(lambda: not window.burst_running())
        close_confirmation.close_without_confirmation(window)
        window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        pulse_streamer_use.reset()
        self._dir.cleanup()

    def _run(self, start):
        self.assertTrue(start())
        self.assertTrue(_wait(lambda: not self.window.burst_running()))

    def _led_on_at_reference(self):
        """LED at the reference frequency: a constant I/Q offset (beat 0),
        ~55 counts at phase 0 in the simulator."""
        w = self.window
        w.led_check.setChecked(True)
        w.led_frequency_spin.setValue(w.frequency_spin.value())

    def _item(self, kind):
        combo = self.window.image_combo
        return combo.model().item(combo.findText(kind))

    def test_new_controls_have_tooltips(self):
        w = self.window
        self.assertEqual(w.take_background_button.text(), "Take background (modulation off)")
        tip = w.take_background_button.toolTip()
        self.assertIn("modulation off", tip)
        self.assertIn("DC level", tip)
        self.assertIn("restored", tip)
        for widget in (w.take_background_button, w.clear_background_button,
                       w.save_burst_button, w.save_frames_check, w.background_label,
                       w.background_warning, w.result_labels["r"]):
            self.assertTrue(widget.toolTip(), widget)
        self.assertEqual(w.background_label.text(), "Background: none")
        self.assertFalse(w.clear_background_button.isEnabled())
        self.assertFalse(w.save_burst_button.isEnabled())
        self.assertFalse(w.save_frames_check.isChecked())
        for kind in bgmod.BACKGROUND_KINDS:
            self.assertFalse(self._item(kind).isEnabled(), kind)
            tip = w.image_combo.itemData(w.image_combo.findText(kind), 3)  # ToolTipRole
            self.assertIn("Needs a valid background", tip)

    def test_background_with_modulation_off_dc_kept_and_led_restored(self):
        w = self.window
        self._led_on_at_reference()
        w.led_offset_spin.setValue(30.0)
        before = w.get_settings().led
        self._run(w.take_background)
        self.assertIsNone(w.last_error)
        self.assertIsNotNone(w.background)
        used = self.configured[-1].led                         # the background burst's LED
        self.assertTrue(used.enabled)                          # DC level stays on
        self.assertFalse(used.modulation)                      # ModulationMode Off
        self.assertEqual(used.offset_percent, 30.0)
        self.assertEqual(used.frequency_hz, before.frequency_hz)
        writes = self.camera.led_writes
        self.assertNotIn(("SignalGeneratorAmplitude", 0.0), writes)  # never amplitude 0
        off = writes.index(("SignalGeneratorModulationMode", "Off"))
        self.assertIn(("SignalGeneratorOffset", 30.0), writes[off - 1:off])
        self.assertEqual(w.background.led_modulation_mode, "Off")    # read back
        self.assertIsNone(w.background.residual_modulation_percent)
        self.assertEqual(self.set_leds[-1], before)            # previous settings restored
        self.assertEqual(self.camera.led, before)
        self.assertEqual(self.camera.led_modulation_mode(), "On")    # previous mode back
        self.assertIn(("SignalGeneratorModulationMode", "On"), writes[off:])
        self.assertEqual(w.background.settings["led"]["offset_percent"], 30.0)
        self.assertFalse(w.background.settings["led"]["modulation"])
        self.assertIsNone(w.last_result)                       # not shown as a burst
        self.assertIn("Internal 1037 Hz, 10 periods/frame, sensitivity 0.05, AC, LED DC 30 %",
                      w.background_label.text())
        self.assertIn("LED ModulationMode Off (DC kept), LED settings restored "
                      "(ModulationMode On)", w.status_label.text())
        self.assertFalse(w.background_warning.isVisible())
        # The burst afterwards has the modulation again (simulator: ~55 counts).
        self._run(w.start_burst)
        self.assertEqual(self.configured[-1].led, before)
        # The background has no LED signal: time means at the fixed pattern.
        self.assertLess(abs(w.background.mean_i.mean() - 512), 5)

    def test_led_off_stays_off_and_restored_after_a_failure(self):
        w = self.window
        self._run(w.take_background)
        self.assertEqual(self.set_leds, [])                    # nothing to restore
        self.assertFalse(self.configured[-1].led.enabled)
        self.assertFalse(self.camera.led.enabled)
        self.assertIn("LED off", w.background_label.text())
        # The burst fails: the LED comes back.
        w.clear_background()
        w.led_check.setChecked(True)
        w.reference_combo.setCurrentText("External")
        w.timeout_spin.setValue(0.5)
        with patch.object(self.camera, "acquire_burst", side_effect=RuntimeError("no data")):
            self._run(w.take_background)
        self.assertIsNotNone(w.last_error)
        self.assertIsNone(w.background)
        self.assertEqual(self.set_leds[-1], w.get_settings().led)
        self.assertEqual(self.camera.led_modulation_mode(), "On")    # restored after failure
        self.assertEqual(self.camera.led_nodes["SignalGeneratorAmplitude"], 10.0)
        self.assertNotIn(("SignalGeneratorAmplitude", 0.0), self.camera.led_writes)

    def test_fallback_without_modulation_mode_warns_of_the_residual(self):
        w = self.window
        self.camera.modulation_mode_writable = False   # the node is read-only "On"
        self.camera.led_nodes["SignalGeneratorModulationMode"] = "On"
        self._led_on_at_reference()
        self._run(w.take_background)
        self.assertIsNone(w.last_error)
        bg = w.background
        self.assertEqual(bg.residual_modulation_percent, 1.0)     # the node minimum
        self.assertIn(("SignalGeneratorAmplitude", 1.0), self.camera.led_writes)
        self.assertNotIn(("SignalGeneratorAmplitude", 0.0), self.camera.led_writes)
        self.assertTrue(w.background_warning.isVisible())
        self.assertIn("residual LED modulation of 1 %", w.background_warning.text())
        self.assertIn("residual 1 %", w.status_label.text())
        self.assertEqual(self.camera.led_nodes["SignalGeneratorAmplitude"], 10.0)  # restored
        self.assertEqual(bg.metadata()["residual_modulation_percent"], 1.0)
        self.assertIn("residual modulation", bg.metadata()["led"])

    def test_led_spin_boxes_clamped_to_the_camera_ranges(self):
        w = self.window
        self.assertEqual(w.led_amplitude_spin.minimum(), 1.0)
        self.assertEqual(w.led_amplitude_spin.maximum(), 100.0)
        w.led_amplitude_spin.setValue(0.0)
        self.assertEqual(w.led_amplitude_spin.value(), 1.0)
        self.assertEqual(w.led_offset_spin.minimum(), 0.0)
        self.assertEqual(w.led_frequency_spin.maximum(), 135000.0)
        self.assertIn("Camera range 1-100 %", w.led_amplitude_spin.toolTip())

    def test_out_of_range_led_values_are_refused_not_sent(self):
        w = self.window
        # The camera's own node refuses, as the real C4 did at the rig.
        with self.assertRaises(LockInCameraError) as caught:
            self.camera._write("SignalGeneratorAmplitude", 0.0)
        self.assertIn("must be greater than or equal 1.000000", str(caught.exception))
        # Driver/simulator API: refused before any write.
        writes = list(self.camera.led_writes)
        with self.assertRaises(ValueError) as caught:
            self.camera.set_led(LedSettings(enabled=True, amplitude_percent=0.0))
        self.assertIn("LED amplitude 0 % is outside the camera's range 1-100 %",
                      str(caught.exception))
        with self.assertRaises(ValueError):
            self.camera.configure(LockInSettings(led=LedSettings(enabled=True,
                                                                 offset_percent=150.0)))
        self.assertEqual(self.camera.led_writes, writes)
        # Window: a value the camera's range no longer allows is refused with
        # a message, and nothing is started.
        self.camera.led_limits = dict(self.camera.led_limits,
                                      amplitude_percent=NodeLimits(20.0, 100.0))
        w.led_check.setChecked(True)
        with patch.object(QMessageBox, "critical") as critical:
            self.assertFalse(w.start_burst())
            self.assertFalse(w.take_background())
        self.assertEqual(critical.call_count, 2)
        self.assertIn("outside the camera's range 20-100 %", critical.call_args[0][2])
        self.assertFalse(w.burst_running())
        self.assertEqual(self.camera.led_writes, writes)

    def test_subtraction_r_and_phase_in_the_window(self):
        w = self.window
        self._led_on_at_reference()
        self._run(w.take_background)
        self._run(w.start_burst)
        background = w.background_for_burst()
        self.assertIs(background, w.background)
        burst = w.last_result["burst"]
        d_i = burst.i.mean(axis=0) - w.background.mean_i
        d_q = burst.q.mean(axis=0) - w.background.mean_q
        for kind, want in ((bgmod.I_MINUS_BACKGROUND, d_i), (bgmod.Q_MINUS_BACKGROUND, d_q),
                           (bgmod.AMPLITUDE_R, np.hypot(d_i, d_q)),
                           (bgmod.PHASE_DIQ, np.degrees(np.arctan2(d_q, d_i)))):
            self.assertTrue(self._item(kind).isEnabled(), kind)
            w.image_combo.setCurrentText(kind)
            shown = w.image_view.getImageItem().image.T
            np.testing.assert_allclose(shown, want, atol=1e-4, err_msg=kind)
        # The simulated LED at the reference frequency: R ~ 55 counts, phase ~ 0
        # (dead pixels read 0 in burst and background alike: R = 0 there).
        live = np.ones(SHAPE, bool)
        live[self.camera.dead_pixels] = False
        r = np.hypot(d_i, d_q)[live]
        self.assertAlmostEqual(float(np.median(r)), 55.0, delta=2.0)
        self.assertLess(abs(float(np.median(np.degrees(np.arctan2(d_q, d_i))[live]))), 3.0)
        self.assertIn("mean ", w.result_labels["r"].text())
        self.assertIn("50 % ", w.result_labels["r"].text())
        self.assertAlmostEqual(w.last_r_statistics["mean"], float(np.hypot(d_i, d_q).mean()))

    def test_phase_uses_a_cyclic_map_and_fixed_range(self):
        w = self.window
        self._led_on_at_reference()
        self._run(w.take_background)
        self._run(w.start_burst)
        w.image_combo.setCurrentText(bgmod.PHASE_DIQ)
        self.assertEqual(w.phase_colormap_name, "twilight")
        self.assertEqual(tuple(w.image_view.getImageItem().levels), PHASE_LEVELS)
        self.assertFalse(w.colormap_combo.isEnabled())
        self.assertIn("cyclic", w.colormap_combo.toolTip())
        w.image_combo.setCurrentText(bgmod.AMPLITUDE_R)
        self.assertTrue(w.colormap_combo.isEnabled())

    def test_stale_background_is_flagged_and_not_subtracted(self):
        w = self.window
        self._run(w.take_background)
        self._run(w.start_burst)
        w.image_combo.setCurrentText(bgmod.AMPLITUDE_R)
        self.assertFalse(w.background_warning.isVisible())
        # Compared: the frame count.
        frames = w.frames_spin.value()
        w.frames_spin.setValue(frames + 2)
        self.assertIn("frames", w.background_warning.text())
        w.frames_spin.setValue(frames)
        # Not compared: LED modulation frequency and amplitude.
        w.led_frequency_spin.setValue(900.0)
        w.led_amplitude_spin.setValue(50.0)
        self.assertFalse(w.background_warning.isVisible())
        # Compared: the LED's DC level (on/off, offset).
        w.led_check.setChecked(True)
        self.assertIn("LED DC level", w.background_warning.text())
        w.led_check.setChecked(False)
        self.assertFalse(w.background_warning.isVisible())
        w.sensitivity_spin.setValue(0.1)
        self.assertTrue(w.background_warning.isVisible())
        self.assertIn("sensitivity", w.background_warning.text())
        # The last burst still matches its background, so it is still subtracted.
        self.assertIsNotNone(w.background_for_burst())
        self._run(w.start_burst)
        self.assertIsNone(w.background_for_burst())
        self.assertIn("stale", w.burst_background_problem())
        self.assertFalse(self._item(bgmod.AMPLITUDE_R).isEnabled())
        self.assertNotIn(w.image_combo.currentText(), bgmod.BACKGROUND_KINDS)
        self.assertTrue(w.result_labels["r"].text().startswith("— (Background stale"))
        tip = w.image_combo.itemData(w.image_combo.findText(bgmod.PHASE_DIQ), 3)
        self.assertIn("sensitivity", tip)
        for change in (lambda: w.frequency_spin.setValue(1100.0),
                       lambda: w.n_periods_spin.setValue(20),
                       lambda: w.coupling_combo.setCurrentText("DC")):
            w.sensitivity_spin.setValue(0.05)
            w.frequency_spin.setValue(1037.0)
            w.n_periods_spin.setValue(10)
            w.coupling_combo.setCurrentText("AC")
            self.assertIsNone(w.background_problem())
            change()
            self.assertIsNotNone(w.background_problem())
        w.clear_background()
        self.assertEqual(w.background_label.text(), "Background: none")
        self.assertFalse(w.background_warning.isVisible())

    def test_save_burst_writes_pages_and_settings(self):
        w = self.window
        self._led_on_at_reference()
        self._run(w.take_background)
        self._run(w.start_burst)
        w.save_frames_check.setChecked(True)
        paths = w.save_burst()
        self.assertEqual(len(paths), 4)
        self.assertTrue(all(Path(p).parent == Path(self._dir.name) for p in paths))
        self.assertTrue(paths[0].name.startswith("c4_burst_"))
        meta = json.loads(paths[1].read_text(encoding="utf-8"))
        self.assertEqual(meta["pages"], list(saving.MEAN_PAGES + saving.BACKGROUND_PAGES))
        self.assertEqual(len(saving.read_pages(paths[0])), 8)
        self.assertEqual(meta["frame_count"], w.frames_spin.value())
        self.assertTrue(meta["led_settings"]["enabled"])
        self.assertEqual(meta["temperatures_c"], {"Mainboard": 41.0, "Optic": 35.0})
        self.assertIn("reference_frequency_hz", meta["read_back"])
        self.assertEqual(meta["background"]["settings"]["sensitivity"], 0.05)
        self.assertIsNotNone(meta["background"]["timestamp"])
        self.assertEqual(meta["camera"]["serial"], "sim")
        self.assertEqual(len(saving.read_pages(paths[2])), w.frames_spin.value())
        self.assertIn("Burst saved", w.status_label.text())
        # Stale background: saved without the background pages, and why.
        w.sensitivity_spin.setValue(0.1)
        self._run(w.start_burst)
        w.save_frames_check.setChecked(False)
        paths = w.save_burst()
        meta = json.loads(paths[1].read_text(encoding="utf-8"))
        self.assertEqual(meta["pages"], ["I_mean", "Q_mean"])
        self.assertIn("stale", meta["background_note"])
        self.assertFalse(meta["background_used"])


if __name__ == "__main__":
    unittest.main()
