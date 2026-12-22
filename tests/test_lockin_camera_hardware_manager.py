"""HardwareManager and the optional lock-in camera (no hardware).

No "lockInCamera" section: no device, no summary row. With one: SIM/OK
row; a failing or unknown camera is a WARN row and startup continues; the
camera is released at shutdown within its bound, with its own row.
"""

import copy
import time
import unittest
from unittest.mock import Mock, patch

from config.config_manager import ConfigManager
from framework.logging_setup import format_status_line
from hardware import hardware_manager as hm
from hardware.hardware_manager import HardwareManager
from hardware.lockin_camera.sim_lockin_camera import SimLockInCamera

SECTION = {
    "type": "heliCamC4", "ctiFile": None, "serialNumber": "145066",
    "ipAddress": "192.168.2.71", "referenceInput": "FI2", "recordingTriggerInput": None,
    "defaults": {"sensitivity": 0.05, "coupling": "AC", "timeConstantNPeriods": 10,
                 "referenceFrequencyHz": 1037.0, "expectedFrequencyDeviationPercent": 2,
                 "burstFrameCount": 20, "fetchTimeoutS": 10.0},
}


def _set_channel(pg, name, value):
    """Add (value) or remove (None) one named channel of the in-memory copy."""
    keep = [i for i, n in enumerate(pg["channelNames"]) if n != name]
    pg["channelNames"] = [pg["channelNames"][i] for i in keep]
    pg["channelValues"] = [pg["channelValues"][i] for i in keep]
    if value is not None:
        pg["channelNames"].append(name)
        pg["channelValues"].append(value)


def config_with_lockin(section=SECTION, reference_channel=True, start_trigger=0):
    """The real config in memory, with the lock-in section and channels set
    here (start_trigger None: no "lockInStartTrigger"), so the result does
    not depend on what setupInfo.json currently holds."""
    config = ConfigManager("config/setupInfo.json")
    config.load()
    config.config = copy.deepcopy(config.config)
    if section is None:
        config.config.pop("lockInCamera", None)
    else:
        config.config["lockInCamera"] = copy.deepcopy(section)
    pg = config.config["pulseGenerator"]
    if not reference_channel and "lockInReference" in pg["channelNames"]:
        keep = [i for i, n in enumerate(pg["channelNames"]) if n != "lockInReference"]
        pg["channelNames"] = [pg["channelNames"][i] for i in keep]
        pg["channelValues"] = [pg["channelValues"][i] for i in keep]
    if reference_channel:
        pg = config.config["pulseGenerator"]
        if "lockInReference" not in pg["channelNames"]:
            pg["channelNames"] = list(pg["channelNames"]) + ["lockInReference"]
            pg["channelValues"] = list(pg["channelValues"]) + [4]
    _set_channel(config.config["pulseGenerator"], "lockInStartTrigger", start_trigger)
    return config


def _small_sim(**kwargs):
    return SimLockInCamera(shape=(20, 16), **kwargs)


def _initialized(config, force_sim=True):
    """initialize() with a small simulated sensor (fast)."""
    manager = HardwareManager(config, force_sim=force_sim)
    with patch.object(hm, "SimLockInCamera", _small_sim):
        manager.initialize()
    return manager


class StartupTests(unittest.TestCase):
    def tearDown(self):
        manager = getattr(self, "manager", None)
        if manager is not None:
            manager.shutdown()

    def test_no_section_no_device_no_row(self):
        self.manager = _initialized(config_with_lockin(section=None, reference_channel=False))
        self.assertNotIn("lockin_camera", self.manager.hardware)
        labels = [row[0] for row in self.manager.startup_rows()]
        self.assertNotIn("Lock-in camera", labels)

    def test_sim_row_and_reference_channel(self):
        self.manager = _initialized(config_with_lockin())
        camera = self.manager.hardware["lockin_camera"]
        self.assertIsInstance(camera, SimLockInCamera)
        self.assertIs(camera.pulse_streamer, self.manager.hardware["pulse_streamer"])
        self.assertEqual(camera.defaults.expected_deviation_percent, 2)
        self.assertEqual(camera.defaults.reference_input, "FI2")
        rows = [format_status_line(*row) for row in self.manager.startup_rows()]
        self.assertIn("Lock-in camera  SIM     simulated", rows)
        self.assertTrue(rows[-1].endswith("lock-in ref 4, lock-in start trigger 0"), rows[-1])

    def test_channels_row_without_start_trigger(self):
        self.manager = _initialized(config_with_lockin(start_trigger=None))
        rows = [format_status_line(*row) for row in self.manager.startup_rows()]
        self.assertTrue(rows[-1].endswith("lock-in ref 4"), rows[-1])

    def test_failure_is_a_warning_and_startup_continues(self):
        with patch.object(SimLockInCamera, "connect", side_effect=OSError("cable")):
            with self.assertLogs("nv_control.summary", "WARNING") as logs:
                self.manager = _initialized(config_with_lockin())
        self.assertNotIn("lockin_camera", self.manager.hardware)
        self.assertIn("magnet", self.manager.hardware)
        self.assertIn("Lock-in camera  WARN    not available: OSError: cable (see log); "
                      "app continues", logs.output[0])

    def test_unknown_type_is_a_warning(self):
        section = dict(SECTION, type="mystery")
        manager = HardwareManager(config_with_lockin(section), force_sim=False)
        manager.hardware = {"channels": {}}
        manager._initialize_lockin_camera()
        self.assertNotIn("lockin_camera", manager.hardware)
        self.assertIsInstance(manager._lockin_error, ValueError)

    def test_real_type_builds_helicam_and_reports_identity(self):
        fake = Mock()
        fake.identity_text.return_value = "heliCam C4 S41U SN 145066, fw 1.11.0"
        manager = HardwareManager(config_with_lockin(), force_sim=False)
        manager.hardware = {"channels": {}}
        with patch.object(hm, "HeliCamC4", return_value=fake) as cls:
            manager._initialize_lockin_camera()
        kwargs = cls.call_args.kwargs
        self.assertEqual(kwargs["serial_number"], "145066")
        self.assertIsNone(kwargs["cti_file"])
        self.assertEqual(kwargs["defaults"]["referenceInput"], "FI2")
        fake.connect.assert_called_once()
        self.assertEqual(manager._lockin_startup_row(None),
                         ("Lock-in camera", "OK", "heliCam C4 S41U SN 145066, fw 1.11.0"))


class ShutdownTests(unittest.TestCase):
    def _shutdown(self, camera):
        manager = HardwareManager(config_manager=None)
        manager.hardware = {"lockin_camera": camera}
        with self.assertLogs("nv_control.summary", "INFO"):
            manager.shutdown()
        return dict((label, (state, detail)) for label, state, detail in manager.shutdown_rows)

    def test_released_ok(self):
        camera = Mock(spec=["close", "close_problems"], close_problems=[])
        rows = self._shutdown(camera)
        camera.close.assert_called_once()
        self.assertEqual(rows["Lock-in camera"],
                         ("OK", "acquisition stopped, LED off, device released"))

    def test_close_problems_reported(self):
        camera = Mock(spec=["close", "close_problems"], close_problems=["destroy failed: x"])
        rows = self._shutdown(camera)
        self.assertEqual(rows["Lock-in camera"], ("FAILED", "destroy failed: x"))

    def test_bounded(self):
        camera = Mock(spec=["close"])
        camera.close.side_effect = lambda: time.sleep(1.0)
        with patch.object(hm, "LOCKIN_CAMERA_CLOSE_TIMEOUT_S", 0.1):
            started = time.monotonic()
            rows = self._shutdown(camera)
        self.assertLess(time.monotonic() - started, 0.8)
        self.assertEqual(rows["Lock-in camera"][0], "TIMEOUT")

    def test_sim_camera_closed_after_the_other_devices(self):
        manager = _initialized(config_with_lockin())
        camera = manager.hardware["lockin_camera"]
        manager.shutdown()
        self.assertTrue(camera.closed)
        self.assertEqual(manager.shutdown_rows[-1][0], "Lock-in camera")
        self.assertEqual(manager.shutdown_rows[-1][1], "OK")


if __name__ == "__main__":
    unittest.main()
