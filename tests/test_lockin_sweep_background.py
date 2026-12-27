"""The lock-in ODMR sweep's own background, in FM and chop mode (sim), and
recovery from an invalid camera handle (rig, 2026-12-27).

- Order of events: modulation held off → settle → background burst →
  camera stopped → modulation restored → settle (as at a loop start:
  max(50 ms, 4 passes, the sweep's settle)) → first point's burst, which
  succeeds.
- The log line names the background per mode: "FM: A0 0 V, MW on" /
  "MW switch held off".
- An InvalidHandleException on the stop after a burst marks the camera for
  reconnection; the next action releases and reopens it (real driver with
  fake GenTL objects, and the simulator), reconfigures it, and works; in the
  window a later Test burst works without restarting the app.
"""

import sys
import tempfile
import time
import unittest

import numpy as np
from PyQt6.QtCore import QCoreApplication, QEvent
from PyQt6.QtWidgets import QApplication

_APP = QApplication.instance() or QApplication(sys.argv[:1])

from framework import mw_chop as chop  # noqa: E402
from framework import pulse_streamer_use  # noqa: E402
from gui import close_confirmation  # noqa: E402
from gui.lockin_camera_window import LockInCameraWindow  # noqa: E402
from gui.lockin_odmr_sweep import background_gate_text  # noqa: E402
from hardware.lockin_camera.heliCam_c4 import HeliCamC4  # noqa: E402
from hardware.lockin_camera.settings import (  # noqa: E402
    LockInSettings,
    LockInTimeout,
    is_invalid_handle,
)
from hardware.lockin_camera.sim_lockin_camera import SimLockInCamera  # noqa: E402
from hardware.microwave.sim_microwave import SimMicrowave  # noqa: E402
from hardware.pulse_streamer.sim_pulse_streamer import SimPulseStreamer  # noqa: E402
from tests import test_lockin_camera_driver as fakes  # noqa: E402

REF, START, MW, LASER, A0 = 4, 0, 2, 1, 0
CHANNELS = {"lockInReference": REF, "lockInStartTrigger": START, "MW": MW,
            "greenLaser": LASER, "flipMF_X": 6}
ANALOG = {"fmModulation": A0, "aomPower": 1}
SHAPE = (24, 20)


def _wait(predicate, timeout_s=30.0):
    end = time.monotonic() + timeout_s
    while not predicate() and time.monotonic() < end:
        _APP.processEvents()
        time.sleep(0.002)
    _APP.processEvents()
    return predicate()


class InvalidHandleException(Exception):
    """Named as genicam's."""


RIG_ERROR = InvalidHandleException(
    "GenTL exception: Given handle does not support the operation. (Message from the "
    "source: WriteRemoteMemory failed! Error!) (ID: -1006)")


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
        self.events = []
        self._instrument()
        hardware = {"lockin_camera": self.camera, "pulse_streamer": self.pulse,
                    "microwave": self.mw, "channels": CHANNELS, "analog_channels": ANALOG}
        self.window = w = LockInCameraWindow(hardware, data_directory=self._dir.name)
        w.loop_sleep = lambda s: self.events.append(("settle", round(s, 6)))
        w.settle_spin.setValue(0)
        w.frames_spin.setValue(4)
        w.timeout_spin.setValue(2.0)
        w.reference_combo.setCurrentText("External")
        s = w.sweep
        s.settle_spin.setValue(0)
        s.points_spin.setValue(3)
        s.start_spin.setValue(2.861)
        s.stop_spin.setValue(2.881)
        s.sleep = lambda seconds: None

    def _instrument(self):
        """Record loop changes, bursts and camera stops, in order."""
        pulse, camera, events = self.pulse, self.camera, self.events
        start_loop = pulse.start_loop

        def recording_start_loop(period_ns, windows, info=None, analog=None):
            if analog:
                label = "loop: FM on"
            elif MW in windows and windows[MW] == [(0, period_ns)]:
                label = "loop: FM off"                  # MW held on, A0 0 V
            elif MW in windows:
                label = "loop: chop on"
            else:
                label = "loop: chop off"
            events.append(label)
            return start_loop(period_ns, windows, info=info, analog=analog)
        pulse.start_loop = recording_start_loop
        acquire = camera._acquire_burst

        def recording_acquire(timeout_s=None):
            events.append("burst start")
            burst = acquire(timeout_s)
            events.append("burst end")
            return burst
        camera._acquire_burst = recording_acquire
        stop = camera._stop_after_burst

        def recording_stop():
            events.append("camera stopped")
            return stop()
        camera._stop_after_burst = recording_stop

    def tearDown(self):
        window = self.window
        _wait(lambda: not window.busy())
        close_confirmation.close_without_confirmation(window)
        window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        pulse_streamer_use.reset()
        self._dir.cleanup()

    def run_sweep(self):
        s = self.window.sweep
        self.assertTrue(s.start())
        self.assertTrue(_wait(lambda: not s.running()))
        self.assertTrue(_wait(lambda: not self.window.busy()))
        return s

    def after_configure(self):
        """The events from the background on (after the loop start)."""
        first = self.events.index("burst start")
        return self.events[first - 2:]


class InSweepBackgroundTests(_WindowCase):

    def check_order(self, off, on, settle):
        s = self.run_sweep()
        self.assertIsNone(s.summary["error"])
        self.assertEqual(int(s.data.measured().sum()), 3)          # every point
        self.assertEqual(self.after_configure()[:10], [
            off, ("settle", settle), "burst start", "burst end", "camera stopped",
            on, ("settle", settle), "burst start", "burst end", "camera stopped"])

    def test_fm_order_and_first_point(self):
        w = self.window
        w.mw_chop_check.setChecked(True)
        w.set_mw_mode(chop.MODE_FM)
        with self.assertLogs("gui.lockin_odmr_sweep", "INFO") as logs:
            self.check_order("loop: FM off", "loop: FM on", 0.05)
        self.assertIn("background 1 taken (FM: A0 0 V, MW on)", "\n".join(logs.output))
        self.assertNotIn("MW switch held off", "\n".join(logs.output))

    def test_chop_order_and_first_point(self):
        w = self.window
        w.mw_chop_check.setChecked(True)
        with self.assertLogs("gui.lockin_odmr_sweep", "INFO") as logs:
            self.check_order("loop: chop off", "loop: chop on", 0.05)
        self.assertIn("background 1 taken (MW switch held off)", "\n".join(logs.output))

    def test_settle_is_four_passes_with_a_long_quarter_period_pass(self):
        w = self.window
        w.quarter_check.setChecked(True)
        w.start_divider_spin.setValue(64)              # pass 64 x P = 61.7 ms
        w.mw_chop_check.setChecked(True)
        w.set_mw_mode(chop.MODE_FM)
        from hardware.pulse_streamer.loop_sequence import quarter_period_ns
        pass_ns = 64 * quarter_period_ns(1037.0)
        settle = round(4 * pass_ns * 1e-9, 6)
        self.assertGreater(settle, 0.2)
        self.check_order("loop: FM off", "loop: FM on", settle)

    def test_sweep_settle_longer_than_the_loop_settle_wins(self):
        w = self.window
        w.mw_chop_check.setChecked(True)
        w.sweep.settle_spin.setValue(120)
        self.check_order("loop: chop off", "loop: chop on", 0.12)

    def test_gate_text(self):
        from framework import lockin_background as bgmod
        from types import SimpleNamespace
        self.assertEqual(background_gate_text(SimpleNamespace(method=bgmod.METHOD_FM_OFF)),
                         "FM: A0 0 V, MW on")
        self.assertEqual(background_gate_text(SimpleNamespace(method=bgmod.METHOD_FM_BOTH)),
                         "FM: A0 0 V, MW on")
        self.assertEqual(background_gate_text(
            SimpleNamespace(method=bgmod.METHOD_MW_CHOP_OFF)), "MW switch held off")


class WindowRecoveryTests(_WindowCase):

    def test_sweep_fails_mid_run_then_the_next_burst_reconnects(self):
        """As on the rig: points 1 and 2 fine, point 3 times out and the
        stop finds an invalid handle; the next Test burst works."""
        w = self.window
        w.mw_chop_check.setChecked(True)
        w.set_mw_mode(chop.MODE_FM)
        w.sweep.points_spin.setValue(5)
        camera = self.camera
        acquire = camera._acquire_burst
        count = [0]

        def failing_third_point(timeout_s=None):
            count[0] += 1
            if count[0] == 4:                         # background + 2 points, then
                camera.timeout_next_burst = True
                camera.invalid_handle_on_stop = True
            return acquire(timeout_s)
        camera._acquire_burst = failing_third_point
        with self.assertLogs("hardware.lockin_camera.sim_lockin_camera", "ERROR") as logs:
            s = self.run_sweep()
        self.assertIn("No lock-in data within", s.summary["error"])
        self.assertEqual(int(s.data.measured().sum()), 2)
        self.assertIn("reconnected before the next action", "\n".join(logs.output))
        self.assertTrue(camera.needs_reconnect)
        self.assertIn("connection was lost", w.status_label.text())
        with self.assertLogs("hardware.lockin_camera.sim_lockin_camera", "WARNING") as logs:
            self.assertTrue(w.start_burst())
            self.assertTrue(_wait(lambda: not w.busy()))
        self.assertIn("Lock-in camera reconnected (1 since start)", "\n".join(logs.output))
        self.assertIsNone(camera.needs_reconnect)
        self.assertEqual(camera.reconnects, 1)
        self.assertIsNotNone(w.last_result)
        self.assertIsNone(w.last_error)


class SimRecoveryTests(unittest.TestCase):

    def test_reconnect_reapplies_the_settings(self):
        camera = SimLockInCamera(shape=SHAPE)
        camera.connect()
        settings = LockInSettings(settle_s=0, burst_frames=4)
        camera.configure(settings)
        camera.timeout_next_burst = True
        camera.invalid_handle_on_stop = True
        with self.assertRaises(LockInTimeout):
            camera.acquire_burst()
        self.assertIn("stop after a burst", camera.needs_reconnect)
        burst = camera.acquire_burst()
        self.assertEqual(burst.i.shape, (4, *SHAPE))
        self.assertEqual(camera.settings, settings)
        self.assertEqual(camera.reconnects, 1)


class DriverRecoveryTests(unittest.TestCase):
    """The real driver on fake GenTL objects."""

    def setUp(self):
        import os

        handle, self.cti = tempfile.mkstemp(suffix=".cti")
        os.close(handle)
        self.addCleanup(os.remove, self.cti)

    def test_is_invalid_handle(self):
        self.assertTrue(is_invalid_handle(RIG_ERROR))
        self.assertTrue(is_invalid_handle(RuntimeError("x WriteRemoteMemory failed! y")))
        self.assertFalse(is_invalid_handle(RuntimeError("timeout")))

    def test_stop_with_invalid_handle_then_release_reconnect_reconfigure(self):
        frames, height, width = 4, 4, 5
        _i10, _q10, raw_i, raw_q = fakes.DriverTests._raw_burst(frames, height, width)
        parts, chunks = fakes.multipart(raw_i, raw_q)
        camera = fakes.FakeCamera(components=parts, chunks=chunks, timeout=True)
        camera.node_map.READ = dict(fakes.FakeNodeMap.READ, Width=width, Height=height)
        harvester = fakes.FakeHarvester([fakes._device("145066")], camera)
        driver = HeliCamC4(serial_number="145066", cti_file=self.cti,
                           harvester_factory=lambda: harvester)
        driver.connect()
        settings = LockInSettings(reference_source="External", settle_s=0,
                                  burst_frames=frames, fetch_timeout_s=1)
        driver.configure(settings)
        camera.fail["stop"] = RIG_ERROR
        with self.assertLogs("hardware.lockin_camera.heliCam_c4", "WARNING") as logs, \
                self.assertRaises(LockInTimeout):
            driver.acquire_burst()
        text = "\n".join(logs.output)
        self.assertIn("Lock-in camera stop after a burst failed", text)
        self.assertIn("released and reconnected before the next action", text)
        self.assertTrue(driver.needs_reconnect)
        # The link is back: the next burst releases, reopens, reconfigures.
        camera.fail.clear()
        camera.timeout = False
        camera.calls.clear()
        harvester.calls.clear()
        writes_before = len(camera.node_map.writes())
        with self.assertLogs("hardware.lockin_camera.heliCam_c4", "WARNING") as logs:
            burst = driver.acquire_burst()
        text = "\n".join(logs.output)
        self.assertIn("releasing and reconnecting", text)
        self.assertIn("reconnected (1 since start)", text)
        self.assertEqual(camera.calls[0], "destroy")
        self.assertIn("reset", harvester.calls)
        self.assertIn(("create", 0), harvester.calls)
        self.assertGreater(len(camera.node_map.writes()), writes_before)   # reconfigured
        self.assertEqual(driver.settings, settings)
        self.assertIsNone(driver.needs_reconnect)
        self.assertEqual(burst.i.shape, (frames, height, width))
        self.assertTrue(np.all(burst.q >= 500))

    def test_failed_reconnect_is_retried_at_the_next_call(self):
        camera = fakes.FakeCamera(timeout=True)
        harvester = fakes.FakeHarvester([fakes._device("145066")], camera)
        driver = HeliCamC4(serial_number="145066", cti_file=self.cti,
                           harvester_factory=lambda: harvester)
        driver.connect()
        driver.configure(LockInSettings(settle_s=0, burst_frames=4, fetch_timeout_s=1))
        camera.fail["stop"] = RIG_ERROR
        with self.assertLogs("hardware.lockin_camera.heliCam_c4", "WARNING"), \
                self.assertRaises(LockInTimeout):
            driver.acquire_burst()
        harvester.create_error = RuntimeError("TCP error 10061")
        from hardware.lockin_camera.settings import LockInCameraError
        with self.assertLogs("hardware.lockin_camera.heliCam_c4", "WARNING"), \
                self.assertRaisesRegex(LockInCameraError, "connection was lost"):
            driver.led_off()
        self.assertTrue(driver.needs_reconnect)                # tried again next time
        harvester.create_error = None
        camera.fail.clear()
        with self.assertLogs("hardware.lockin_camera.heliCam_c4", "WARNING"):
            driver.led_off()
        self.assertIsNone(driver.needs_reconnect)
        self.assertEqual(driver.reconnects, 1)


if __name__ == "__main__":
    unittest.main()
