"""HeliCamC4 against a fake Harvesters / GenICam node map (no SDK, no camera).

Covers: only diaphus.cti loaded, opening by serial, identity, the feature
write order (internal and external), refusal before writing, read-back
labelling (External values are upper limits), the burst conversion and
shape, the "no reference on FI2?" timeout, LED control and an idempotent
close that runs every step.
"""

import os
import tempfile
import unittest
from contextlib import contextmanager
from types import SimpleNamespace

import numpy as np

from hardware.lockin_camera.heliCam_c4 import (
    EXACT, UPPER_LIMIT, HeliCamC4, discard_frames_for, read_back_text,
)
from hardware.lockin_camera.settings import (
    LedSettings, LockInCameraError, LockInSettings, LockInTimeout,
    frame_rate_problem, validate,
)


class Node:
    def __init__(self, log, name, value=None):
        self._log, self._name, self._value = log, name, value

    @property
    def value(self):
        if isinstance(self._value, Exception):
            raise self._value
        return self._value

    @value.setter
    def value(self, value):
        self._log.append((self._name, value))
        self._value = value

    def execute(self):
        self._log.append((self._name, "execute"))


class FakeNodeMap:
    READ = {
        "DeviceModelName": "heliCam C4", "SensorName": "S41U",
        "DeviceFirmwareVersion": "1.11.0", "DeviceSerialNumber": "145066",
        "Width": 5, "Height": 4, "AcquisitionBurstFrameCount": 6,
        "LockInActualReferenceFrequency": 1037.0, "FrameRate": 94.27,
        "LockInActualTimeConstantNPeriods": 10, "LockInActualBlankDurationNPeriods": 0,
        "DeviceTemperature": 40.5,
    }

    def __init__(self):
        object.__setattr__(self, "log", [])
        object.__setattr__(self, "nodes", {})

    def __getattr__(self, name):
        nodes = object.__getattribute__(self, "nodes")
        if name not in nodes:
            nodes[name] = Node(self.log, name, self.READ.get(name))
            if name == "DeviceTemperatureSelector":
                nodes[name].entries = [SimpleNamespace(symbolic="Mainboard"),
                                       SimpleNamespace(symbolic="Optic")]
        return nodes[name]

    def writes(self):
        return [entry for entry in self.log if entry[1] != "execute"]


class FakeTimeout(Exception):
    pass


FakeTimeout.__name__ = "TimeoutException"


class FakeCamera:
    def __init__(self, components=None, timeout=False):
        self.node_map = FakeNodeMap()
        self.remote_device = SimpleNamespace(node_map=self.node_map)
        self.calls = []
        self.components = components
        self.timeout = timeout
        self.fail = {}

    def _call(self, name):
        self.calls.append(name)
        if name in self.fail:
            raise self.fail[name]

    def start(self):
        self._call("start")

    def stop(self):
        self._call("stop")

    def destroy(self):
        self._call("destroy")

    @contextmanager
    def fetch(self, timeout):
        self.calls.append(("fetch", timeout))
        if self.timeout:
            raise FakeTimeout("timed out")
        yield SimpleNamespace(payload=SimpleNamespace(
            components=[SimpleNamespace(data=c) for c in self.components]))


class FakeHarvester:
    def __init__(self, devices, camera, create_error=None):
        self.device_info_list = devices
        self.camera = camera
        self.files = []
        self.calls = []
        self.create_error = create_error

    def add_file(self, path):
        self.files.append(path)

    def update(self):
        self.calls.append("update")

    def create(self, index):
        self.calls.append(("create", index))
        if self.create_error:
            raise self.create_error
        return self.camera

    def reset(self):
        self.calls.append("reset")


def _device(serial):
    return SimpleNamespace(serial_number=serial, model="C4", id_=f"dev{serial}")


class DriverTests(unittest.TestCase):
    def setUp(self):
        handle, self.cti = tempfile.mkstemp(suffix=".cti")
        os.close(handle)
        self.addCleanup(os.remove, self.cti)

    def _driver(self, devices=None, camera=None, serial="145066", **harvester_kw):
        camera = camera or FakeCamera()
        harvester = FakeHarvester(devices if devices is not None else
                                  [_device("999"), _device("145066")], camera, **harvester_kw)
        driver = HeliCamC4(serial_number=serial, cti_file=self.cti,
                           harvester_factory=lambda: harvester)
        return driver, harvester, camera

    def test_connect_by_serial_loads_only_the_cti(self):
        driver, harvester, camera = self._driver()
        driver.connect()
        self.assertEqual(harvester.files, [self.cti])
        self.assertIn(("create", 1), harvester.calls)
        self.assertEqual(driver.identity["serial"], "145066")
        self.assertEqual(driver.identity_text(), "heliCam C4 S41U SN 145066, fw 1.11.0")
        writes = camera.node_map.writes()
        self.assertIn(("DeviceOperationMode", "LockInCam"), writes)
        self.assertIn(("Scan3dExtractionMethod", "rawIQ"), writes)
        self.assertIn(("LightControllerSource", "Off"), writes)  # LED off at connect

    def test_cti_from_environment(self):
        driver, harvester, _ = self._driver()
        driver.cti_file = None
        old = os.environ.get("DIAPHUS_GENTL64_FILE")
        os.environ["DIAPHUS_GENTL64_FILE"] = self.cti
        try:
            driver.connect()
        finally:
            if old is None:
                os.environ.pop("DIAPHUS_GENTL64_FILE")
            else:
                os.environ["DIAPHUS_GENTL64_FILE"] = old
        self.assertEqual(harvester.files, [self.cti])

    def test_missing_cti_is_an_error(self):
        driver = HeliCamC4(serial_number="1", cti_file=self.cti + ".missing",
                           harvester_factory=lambda: self.fail("no harvester"))
        with self.assertRaises(LockInCameraError):
            driver.connect()

    def test_single_other_device_opens_with_warning(self):
        driver, harvester, _ = self._driver(devices=[_device("777")])
        with self.assertLogs("hardware.lockin_camera.heliCam_c4", "WARNING"):
            driver.connect()
        self.assertIn(("create", 0), harvester.calls)

    def test_wrong_serial_among_several_refused_and_released(self):
        driver, harvester, _ = self._driver(devices=[_device("1"), _device("2")])
        with self.assertRaises(LockInCameraError):
            driver.connect()
        self.assertIn("reset", harvester.calls)
        self.assertFalse(driver.connected)

    def test_no_device(self):
        driver, _, _ = self._driver(devices=[])
        with self.assertRaisesRegex(LockInCameraError, "heliViewer"):
            driver.connect()

    def test_busy_camera_mentions_heliviewer(self):
        driver, harvester, _ = self._driver(create_error=OSError("10061"))
        with self.assertRaisesRegex(LockInCameraError, "heliViewer"):
            driver.connect()
        self.assertIn("reset", harvester.calls)

    def test_configure_internal_write_order_and_read_back(self):
        driver, _, camera = self._driver()
        driver.connect()
        camera.node_map.log.clear()
        settings = LockInSettings(settle_s=0, burst_frames=6)
        rb = driver.configure(settings)
        names = [name for name, _ in camera.node_map.writes()]
        self.assertEqual(names[:6], ["TriggerSelector", "TriggerMode", "TriggerSelector",
                                     "TriggerMode", "TriggerSource", "DeviceOperationMode"])
        self.assertEqual(camera.node_map.writes()[1], ("TriggerMode", "Off"))
        self.assertLess(names.index("LockInTargetReferenceFrequency"),
                        names.index("LockInReferenceSourceType"))
        self.assertNotIn("LockInReferenceSourceSignal", names)
        self.assertIn(("LightControllerSource", "Off"), camera.node_map.writes())
        self.assertEqual(rb["reference_frequency_kind"], EXACT)
        self.assertEqual(rb["temperatures_c"], {"Mainboard": 40.5, "Optic": 40.5})

    def test_configure_external_reads_upper_limits(self):
        driver, _, camera = self._driver()
        driver.connect()
        camera.node_map.log.clear()
        settings = LockInSettings(reference_source="External", settle_s=0,
                                  recording_trigger="FI2",
                                  led=LedSettings(enabled=True, frequency_hz=1027))
        rb = driver.configure(settings)
        writes = camera.node_map.writes()
        self.assertEqual(writes[1:3], [("TriggerMode", "On"), ("TriggerSource", "FI2")])
        self.assertIn(("LockInReferenceSourceSignal", "FI2"), writes)
        self.assertIn(("LockInReferenceFrequencyScaler", "Off"), writes)
        self.assertIn(("LockInExpectedFrequencyDeviation", 2), writes)
        self.assertIn(("LightControllerSource", "SignalGenerator"), writes)
        self.assertIn(("SignalGeneratorFrequency", 1027.0), writes)
        self.assertEqual(rb["reference_frequency_kind"], UPPER_LIMIT)
        self.assertEqual(rb["frame_rate_kind"], UPPER_LIMIT)
        self.assertIn("upper limit", read_back_text(rb))

    def test_invalid_settings_refused_before_any_write(self):
        driver, _, camera = self._driver()
        driver.connect()
        camera.node_map.log.clear()
        for bad in (LockInSettings(burst_frames=7), LockInSettings(sensitivity=1.5),
                    LockInSettings(reference_frequency_hz=100.0),
                    LockInSettings(reference_frequency_hz=135_000.0, n_periods=1)):
            with self.assertRaises(ValueError):
                driver.configure(bad)
        self.assertEqual(camera.node_map.log, [])

    def test_burst_conversion_and_shape(self):
        frames, height, width = 6, 4, 5
        values = np.arange(frames * height * width, dtype=np.uint16)
        raw_i = values * 4 + 2**15        # a high flag bit: removed by % 2**15
        raw_q = (1023 - values % 1024) * 4 + 3
        camera = FakeCamera(components=[raw_i, raw_q])
        driver, _, _ = self._driver(camera=camera)
        driver.connect()
        driver.configure(LockInSettings(settle_s=0, burst_frames=6, fetch_timeout_s=3))
        burst = driver.acquire_burst()
        self.assertEqual(burst.i.shape, (frames, height, width))
        np.testing.assert_array_equal(burst.i.ravel(), values)
        np.testing.assert_array_equal(burst.q.ravel(), 1023 - values % 1024)
        self.assertEqual(burst.i.dtype, np.uint16)
        self.assertEqual(camera.calls, ["start", ("fetch", 3.0), "stop"])
        self.assertIn(("TriggerSoftware", "execute"), camera.node_map.log)
        self.assertEqual(burst.frames_discarded, 0)

    def test_timeout_external_says_no_reference_and_stops(self):
        camera = FakeCamera(timeout=True)
        driver, _, _ = self._driver(camera=camera)
        driver.connect()
        driver.configure(LockInSettings(reference_source="External", settle_s=0))
        with self.assertRaisesRegex(LockInTimeout, r"no reference on FI2\?"), \
                self.assertLogs("hardware.lockin_camera.heliCam_c4", "WARNING"):
            driver.acquire_burst(timeout_s=0.5)
        self.assertEqual(camera.calls[-1], "stop")

    def test_burst_needs_configuration(self):
        driver, _, _ = self._driver()
        driver.connect()
        with self.assertRaises(LockInCameraError):
            driver.acquire_burst()

    def test_close_runs_every_step_once(self):
        driver, harvester, camera = self._driver()
        driver.connect()
        camera.fail["destroy"] = RuntimeError("boom")
        with self.assertLogs("hardware.lockin_camera.heliCam_c4", "ERROR"):
            driver.close()
        self.assertEqual([c for c in camera.calls if isinstance(c, str)], ["stop", "destroy"])
        self.assertIn("reset", harvester.calls)
        self.assertEqual(len(driver.close_problems), 1)
        self.assertIn(("LightControllerSource", "Off"), camera.node_map.writes()[-1:])
        calls = len(camera.calls)
        driver.close()
        self.assertEqual(len(camera.calls), calls)
        self.assertFalse(driver.connected)

    def test_close_without_connect_is_harmless(self):
        HeliCamC4(cti_file=self.cti).close()

    def test_firmware_discard_rule(self):
        self.assertEqual(discard_frames_for("1.11.0"), 0)
        self.assertEqual(discard_frames_for("1.9.2"), 2)
        self.assertEqual(discard_frames_for("1.9.10"), 0)


class SettingsTests(unittest.TestCase):
    def test_defaults_valid(self):
        validate(LockInSettings())
        validate(LockInSettings(reference_source="External"))

    def test_frame_rate_check(self):
        self.assertIsNone(frame_rate_problem(LockInSettings()))
        self.assertIsNotNone(frame_rate_problem(
            LockInSettings(reference_frequency_hz=100_000.0, n_periods=1, coupling="DC")))

    def test_rtio_limit(self):
        with self.assertRaises(ValueError):
            validate(LockInSettings(reference_source="External", reference_input="RTIO6",
                                    reference_frequency_hz=20_000.0))

    def test_from_config(self):
        s = LockInSettings.from_config({"referenceFrequencyHz": 2000, "sensitivity": 0.1,
                                        "coupling": "DC", "burstFrameCount": 40,
                                        "expectedFrequencyDeviationPercent": 5,
                                        "referenceInput": "FI3"})
        self.assertEqual((s.reference_frequency_hz, s.sensitivity, s.coupling,
                          s.burst_frames, s.expected_deviation_percent, s.reference_input),
                         (2000.0, 0.1, "DC", 40, 5, "FI3"))
        self.assertEqual(LockInSettings.from_config(None), LockInSettings())


if __name__ == "__main__":
    unittest.main()
