"""HeliCamC4 against a fake Harvesters / GenICam node map (no SDK, no camera).

Covers: only diaphus.cti loaded, opening by serial, identity, the feature
write order (internal and external), refusal before writing, read-back
labelling (External values are upper limits), the burst conversion and
shape, the "no reference on FI2?" timeout, LED control (node ranges read at
connect, out-of-range values refused before writing, ModulationMode Off for
the background and the fallback to the amplitude minimum) and an idempotent
close that runs every step.

Bursts: the fake camera delivers what the real one does (rig, 2026-12-03):
ONE multi-part buffer with 2 x N_frames Mono16 parts of Height x Width, and
per-part chunk metadata (ChunkPartCount, and ChunkPartType /
ChunkPartFrameNo for the part selected by ChunkPartSelector).
"""

import os
import tempfile
import unittest
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace

import numpy as np

from hardware.lockin_camera.heliCam_c4 import (
    EXACT, UPPER_LIMIT, HeliCamC4, discard_frames_for, read_back_text,
)
from hardware.lockin_camera.settings import NodeLimits
from hardware.lockin_camera.burst import (
    INTERLEAVED, OTHER, PLANAR, SOURCE_ASSUMED, SOURCE_CHUNK, part_layout_text,
)
from hardware.lockin_camera.settings import (
    RECORDING_TRIGGER_READ_BACK, RECORDING_TRIGGER_REQUESTED,
    LedSettings, LockInCameraError, LockInSettings, LockInTimeout,
    frame_rate_problem, validate,
)


class Node:
    def __init__(self, log, name, value=None, fail_writes=None, fail_reads=None):
        self._log, self._name, self._value = log, name, value
        self._fail_writes = fail_writes if fail_writes is not None else {}
        self._fail_reads = fail_reads if fail_reads is not None else {}

    @property
    def value(self):
        if self._name in self._fail_reads:
            raise self._fail_reads[self._name]
        if isinstance(self._value, Exception):
            raise self._value
        return self._value

    @value.setter
    def value(self, value):
        if self._name in self._fail_writes:
            raise self._fail_writes[self._name]
        limits = FakeNodeMap.LIMITS.get(self._name)
        if limits and not limits[0] <= value <= limits[1]:
            # As the real C4 (rig, 2026-12-15).
            raise RuntimeError(
                f"OutOfRangeException in node '{self._name}' while calling "
                f"SetValue({value:g}): Value {value:f} must be greater than or equal "
                f"{limits[0]:f}")
        self._log.append((self._name, value))
        self._value = value

    def execute(self):
        self._log.append((self._name, "execute"))


class ChunkNode:
    """ChunkPartCount / ChunkPartType / ChunkPartFrameNo of the buffer the
    fake camera is delivering; readable only while it is held, like the
    chunk adapter's nodes."""

    def __init__(self, node_map, name):
        self._node_map, self._name = node_map, name

    @property
    def value(self):
        parts = self._node_map.chunk_parts
        if parts is None:
            raise RuntimeError(f"{self._name}: chunk data not available")
        if self._name == "ChunkPartCount":
            if self._node_map.chunk_part_count is not None:
                return self._node_map.chunk_part_count
            return len(parts)
        kind, frame = parts[self._node_map.ChunkPartSelector.value]
        return kind if self._name == "ChunkPartType" else frame


class FakeNodeMap:
    READ = {
        "DeviceModelName": "heliCam C4", "SensorName": "S41U",
        "DeviceFirmwareVersion": "1.11.0", "DeviceSerialNumber": "145066",
        "Width": 5, "Height": 4, "AcquisitionBurstFrameCount": 6,
        "LockInActualReferenceFrequency": 1037.0, "FrameRate": 94.27,
        "LockInActualTimeConstantNPeriods": 10, "LockInActualBlankDurationNPeriods": 0,
        "DeviceTemperature": 40.5,
    }

    # LED generator node ranges (min, max, increment or None), as the C4.
    LIMITS = {
        "SignalGeneratorAmplitude": (1.0, 100.0, None),
        "SignalGeneratorOffset": (0.0, 100.0, 0.1),
        "SignalGeneratorFrequency": (1.0, 135000.0, None),
    }

    CHUNK_NODES = ("ChunkPartCount", "ChunkPartType", "ChunkPartFrameNo")
    # One value per TriggerSelector entry, as on the camera.
    SELECTED_NODES = ("TriggerMode", "TriggerSource")

    def __init__(self):
        object.__setattr__(self, "log", [])
        object.__setattr__(self, "nodes", {})
        # [(kind, frame)] per part while a buffer is held; None otherwise.
        object.__setattr__(self, "chunk_parts", None)
        object.__setattr__(self, "chunk_part_count", None)
        object.__setattr__(self, "fail_writes", {})
        object.__setattr__(self, "fail_reads", {})
        # Node names that don't exist, and nodes reporting read-only access.
        object.__setattr__(self, "missing", set())
        object.__setattr__(self, "read_only", set())

    def __getattr__(self, name):
        nodes = object.__getattribute__(self, "nodes")
        if name in object.__getattribute__(self, "missing"):
            raise AttributeError(f"node {name} not found")
        if name in self.CHUNK_NODES:
            return ChunkNode(self, name)
        if name in self.SELECTED_NODES:
            selector = nodes["TriggerSelector"].value if "TriggerSelector" in nodes else None
            key = f"{name}[{selector}]"
            if key not in nodes:
                nodes[key] = Node(self.log, name, None, self.fail_writes, self.fail_reads)
            return nodes[key]
        if name not in nodes:
            nodes[name] = Node(self.log, name, self.READ.get(name), self.fail_writes,
                               self.fail_reads)
            if name == "DeviceTemperatureSelector":
                nodes[name].entries = [SimpleNamespace(symbolic="Mainboard"),
                                       SimpleNamespace(symbolic="Optic")]
            if name in self.LIMITS:
                node = nodes[name]
                node.min, node.max, increment = self.LIMITS[name]
                if increment is not None:
                    node.inc = increment
        node = nodes[name]
        if name in object.__getattribute__(self, "read_only"):
            # GenICam INode.get_access_mode(): RO = 3.
            node.node = SimpleNamespace(get_access_mode=lambda: 3)
        return node

    def writes(self):
        return [entry for entry in self.log if entry[1] != "execute"]


class FakeTimeout(Exception):
    pass


FakeTimeout.__name__ = "TimeoutException"


def multipart(i_raw, q_raw, order="planar", first_frame=0):
    """The real camera's buffer for raw I and Q [frame, y, x]: one 2-D part
    per channel and frame, plus each part's (ChunkPartType, ChunkPartFrameNo).
    order: "planar" (all I, then all Q: what the rig delivered),
    "interleaved" (I, Q per frame) or "shuffled" (a fixed permutation)."""
    entries = [("I", n) for n in range(len(i_raw))] + [("Q", n) for n in range(len(q_raw))]
    if order == "interleaved":
        entries = [(kind, n) for n in range(len(i_raw)) for kind in ("I", "Q")]
    elif order == "shuffled":
        entries = [entries[k] for k in np.random.default_rng(7).permutation(len(entries))]
    parts = [(i_raw if kind == "I" else q_raw)[n] for kind, n in entries]
    return parts, [(kind, n + first_frame) for kind, n in entries]


class FakeCamera:
    def __init__(self, components=None, timeout=False, chunks=None):
        self.node_map = FakeNodeMap()
        self.remote_device = SimpleNamespace(node_map=self.node_map)
        self.calls = []
        self.components = components
        # Per-part (kind, frame) chunk metadata, or None: no chunk data.
        self.chunks = chunks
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
        self.node_map.chunk_parts = self.chunks
        try:
            yield SimpleNamespace(payload=SimpleNamespace(
                components=[None if c is None else SimpleNamespace(data=c)
                            for c in self.components]))
        finally:
            self.node_map.chunk_parts = None  # buffer requeued: chunks gone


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

    # ---- LED generator ---------------------------------------------------

    def _led_driver(self):
        driver, _, camera = self._driver()
        driver.connect()
        camera.node_map.log.clear()
        return driver, camera.node_map

    def test_led_ranges_read_at_connect(self):
        driver, _ = self._led_driver()
        self.assertEqual(driver.led_limits["amplitude_percent"], NodeLimits(1.0, 100.0, None))
        self.assertEqual(driver.led_limits["offset_percent"], NodeLimits(0.0, 100.0, 0.1))
        self.assertEqual(driver.led_limits["frequency_hz"], NodeLimits(1.0, 135000.0, None))

    def test_background_led_switches_modulation_mode_off_and_never_writes_amplitude(self):
        driver, nm = self._led_driver()
        led = LedSettings(enabled=True, frequency_hz=1037.0, amplitude_percent=10.0,
                          offset_percent=30.0, modulation=False)
        with self.assertLogs("hardware.lockin_camera.heliCam_c4", "INFO") as logs:
            rb = driver.configure(LockInSettings(settle_s=0, led=led))
        writes = nm.writes()
        names = [name for name, _ in writes]
        self.assertIn(("SignalGeneratorModulationMode", "Off"), writes)
        self.assertNotIn("SignalGeneratorAmplitude", names)
        self.assertIn(("SignalGeneratorOffset", 30.0), writes)
        self.assertIn(("SignalGeneratorFrequency", 1037.0), writes)
        self.assertIn(("LightControllerSource", "SignalGenerator"), writes)
        self.assertEqual(rb["led_modulation_mode"], "Off")          # read back
        self.assertIsNone(rb["led_residual_amplitude_percent"])
        self.assertTrue(any("ModulationMode Off (read back)" in line for line in logs.output))
        # Restoring the previous settings: amplitude and ModulationMode On.
        nm.log.clear()
        state = driver.set_led(replace(led, modulation=True))
        self.assertEqual(nm.writes()[:4], [("SignalGeneratorOffset", 30.0),
                                           ("SignalGeneratorAmplitude", 10.0),
                                           ("LightControllerSelector", "LightController0"),
                                           ("SignalGeneratorModulationMode", "On")])
        self.assertEqual(state["modulation_mode"], "On")

    def _fallback(self, driver, nm, expected_mode):
        led = LedSettings(enabled=True, amplitude_percent=10.0, modulation=False)
        with self.assertLogs("hardware.lockin_camera.heliCam_c4", "WARNING") as logs:
            state = driver.set_led(led)
        writes = nm.writes()
        self.assertIn(("SignalGeneratorAmplitude", 1.0), writes)     # the node minimum
        self.assertNotIn(("SignalGeneratorAmplitude", 0.0), writes)
        self.assertNotIn(("SignalGeneratorModulationMode", "Off"), writes)
        self.assertEqual(state["residual_amplitude_percent"], 1.0)
        self.assertEqual(state["modulation_mode"], expected_mode)
        self.assertTrue(any("residual modulation" in line for line in logs.output))

    def test_fallback_when_modulation_mode_is_read_only(self):
        driver, nm = self._led_driver()
        nm.read_only.add("SignalGeneratorModulationMode")
        nm.SignalGeneratorModulationMode._value = "On"
        self._fallback(driver, nm, "On")

    def test_fallback_when_modulation_mode_is_missing(self):
        driver, nm = self._led_driver()
        nm.missing.add("SignalGeneratorModulationMode")
        self._fallback(driver, nm, None)

    def test_out_of_range_led_values_refused_before_any_write(self):
        driver, nm = self._led_driver()
        for led in (LedSettings(enabled=True, amplitude_percent=0.0),
                    LedSettings(enabled=True, offset_percent=101.0),
                    LedSettings(enabled=True, frequency_hz=0.5)):
            with self.assertRaises(ValueError) as caught:
                driver.set_led(led)
            self.assertIn("outside the camera's range", str(caught.exception))
            with self.assertRaises(ValueError):
                driver.configure(LockInSettings(settle_s=0, led=led))
        self.assertEqual(nm.writes(), [])
        # With the modulation off the amplitude isn't written, so not checked.
        driver.set_led(LedSettings(enabled=True, amplitude_percent=0.0, modulation=False))
        self.assertNotIn("SignalGeneratorAmplitude", [n for n, _ in nm.writes()])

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

    def test_recording_trigger_read_back_in_log_line_and_dict(self):
        """The configure INFO line and the read-back name the reference input
        and the recording trigger, read from TriggerMode/TriggerSource with
        TriggerSelector RecordingStart; the selector ends at FrameStart."""
        driver, _, camera = self._driver()
        driver.connect()
        settings = LockInSettings(reference_source="External", settle_s=0,
                                  recording_trigger="FI2")
        with self.assertLogs("hardware.lockin_camera.heliCam_c4", "INFO") as logs:
            rb = driver.configure(settings)
        self.assertEqual(rb["recording_trigger"], "FI2")
        self.assertEqual(rb["recording_trigger_kind"], RECORDING_TRIGGER_READ_BACK)
        self.assertEqual(camera.node_map.TriggerSelector.value, "FrameStart")
        line = [r.getMessage() for r in logs.records if r.levelname == "INFO"][-1]
        self.assertIn("External on FI2, recording trigger FI2", line)
        self.assertNotIn("(requested)", line)

        rb = driver.configure(LockInSettings(settle_s=0))
        self.assertIsNone(rb["recording_trigger"])
        self.assertEqual(rb["recording_trigger_kind"], RECORDING_TRIGGER_READ_BACK)
        self.assertIn("Internal, recording trigger off", read_back_text(rb))

    def test_recording_trigger_unreadable_shows_requested(self):
        driver, _, camera = self._driver()
        driver.connect()
        camera.node_map.fail_reads["TriggerMode"] = RuntimeError("not readable")
        with self.assertLogs("hardware.lockin_camera.heliCam_c4", "INFO") as logs:
            rb = driver.configure(LockInSettings(reference_source="External", settle_s=0,
                                                 recording_trigger="FI2"))
        self.assertEqual(rb["recording_trigger"], "FI2")
        self.assertEqual(rb["recording_trigger_kind"], RECORDING_TRIGGER_REQUESTED)
        self.assertIn("recording trigger FI2 (requested)", read_back_text(rb))
        self.assertTrue(any("not readable" in r.getMessage() for r in logs.records
                            if r.levelname == "WARNING"))
        self.assertTrue(any("recording trigger FI2 (requested)" in r.getMessage()
                            for r in logs.records if r.levelname == "INFO"))

    def test_recording_trigger_differs_from_request_is_a_warning(self):
        """The read-back value is recorded, not the request, and a mismatch
        is a warning."""
        driver, _, camera = self._driver()
        driver.connect()
        driver.configure(LockInSettings(settle_s=0, recording_trigger="FI2"))
        nm = camera.node_map
        nm.TriggerSelector.value = "RecordingStart"
        nm.TriggerSource.value = "FI3"            # what the camera now reports
        nm.TriggerSelector.value = "FrameStart"
        with self.assertLogs("hardware.lockin_camera.heliCam_c4", "WARNING") as logs:
            value, kind = driver._read_recording_trigger(nm, "FI2")
        self.assertEqual((value, kind), ("FI3", RECORDING_TRIGGER_READ_BACK))
        self.assertIn("reads FI3, FI2 was requested", logs.output[0])
        self.assertEqual(nm.TriggerSelector.value, "FrameStart")

    def test_burst_metadata_records_the_recording_trigger(self):
        frames = 6
        i10, q10, raw_i, raw_q = self._raw_burst(frames, 4, 5)
        parts, chunks = multipart(raw_i, raw_q)
        driver, _ = self._burst(parts, chunks, frames=frames, recording_trigger="FI3")
        meta = driver.acquire_burst().metadata()
        self.assertEqual(meta["recording_trigger"], "FI3")
        self.assertEqual(meta["recording_trigger_kind"], RECORDING_TRIGGER_READ_BACK)
        self.assertEqual(meta["read_back"]["recording_trigger"], "FI3")
        self.assertEqual(meta["settings"]["recording_trigger"], "FI3")
        self.assertEqual(meta["shape"], [frames, 4, 5])
        self.assertNotIn("i", meta)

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

    # --- bursts: the real camera's multi-part buffer -------------------

    @staticmethod
    def _raw_burst(frames, height, width):
        """Raw Mono16 I and Q whose 10-bit values encode (channel, frame), so
        a wrong part order shows up: I = frame, Q = 500 + frame, plus a
        per-pixel ramp; I also carries the high flag bit (removed by
        % 2**15)."""
        ramp = (np.arange(height * width) % 7).reshape(height, width)
        frame = np.arange(frames)[:, None, None]
        i10 = (frame + ramp).astype(np.uint16)
        q10 = (500 + frame + ramp).astype(np.uint16)
        return i10, q10, i10 * 4 + 2**15 + 1, q10 * 4 + 3

    def _burst(self, parts, chunks, frames=6, height=4, width=5, **settings_kw):
        camera = FakeCamera(components=parts, chunks=chunks)
        camera.node_map.READ = dict(FakeNodeMap.READ, Width=width, Height=height)
        driver, _, _ = self._driver(camera=camera)
        driver.connect()
        driver.configure(LockInSettings(settle_s=0, burst_frames=frames, fetch_timeout_s=3,
                                        **settings_kw))
        return driver, camera

    def test_rig_layout_120_parts_of_542_x_512(self):
        """Regression for the rig failure 'Expected 2 components (I, Q), got
        120': 60 frames arrive as 120 parts of 542 x 512, I frames first."""
        frames, height, width = 60, 542, 512
        i10, q10, raw_i, raw_q = self._raw_burst(frames, height, width)
        parts, chunks = multipart(raw_i, raw_q, "planar")
        self.assertEqual(len(parts), 120)
        driver, camera = self._burst(parts, chunks, frames, height, width,
                                     reference_frequency_hz=10_000.0, n_periods=10,
                                     sensitivity=0.05, coupling="DC")
        burst = driver.acquire_burst()
        self.assertEqual(burst.i.shape, (60, 542, 512))
        self.assertEqual(burst.q.shape, (60, 542, 512))
        self.assertEqual(burst.i.dtype, np.uint16)
        np.testing.assert_array_equal(burst.i, i10)
        np.testing.assert_array_equal(burst.q, q10)
        self.assertEqual(burst.part_layout["part_count"], 120)
        self.assertEqual(burst.part_layout["order"], PLANAR)
        self.assertEqual(burst.part_layout["order_source"], SOURCE_CHUNK)
        self.assertEqual(burst.raw_max, int(raw_i.max()))
        self.assertEqual(camera.calls, ["start", ("fetch", 3.0), "stop"])
        self.assertIn(("TriggerSoftware", "execute"), camera.node_map.log)
        self.assertEqual(burst.frames_discarded, 0)

    def test_part_order_comes_from_the_metadata(self):
        frames, height, width = 6, 4, 5
        i10, q10, raw_i, raw_q = self._raw_burst(frames, height, width)
        for order, first, expected in (("interleaved", 0, INTERLEAVED),
                                       ("shuffled", 1, OTHER),
                                       ("planar", 17, PLANAR)):
            with self.subTest(order=order):
                parts, chunks = multipart(raw_i, raw_q, order, first_frame=first)
                driver, _ = self._burst(parts, chunks)
                burst = driver.acquire_burst()
                np.testing.assert_array_equal(burst.i, i10)
                np.testing.assert_array_equal(burst.q, q10)
                self.assertEqual(burst.part_layout["order"], expected)
                self.assertEqual(burst.part_layout["first_frame_number"], first)

    def test_without_chunk_data_the_heliotis_layout_is_assumed_and_said(self):
        frames, height, width = 6, 4, 5
        i10, q10, raw_i, raw_q = self._raw_burst(frames, height, width)
        parts, _ = multipart(raw_i, raw_q, "planar")
        driver, _ = self._burst(parts, None)
        with self.assertLogs("hardware.lockin_camera.heliCam_c4", "WARNING") as logs:
            burst = driver.acquire_burst()
        self.assertIn("assumed", "\n".join(logs.output))
        np.testing.assert_array_equal(burst.i, i10)
        np.testing.assert_array_equal(burst.q, q10)
        self.assertEqual(burst.part_layout["order_source"], SOURCE_ASSUMED)
        self.assertIn("assumed", part_layout_text(burst.part_layout))

    def test_configure_enables_part_chunks(self):
        driver, _, camera = self._driver()
        driver.connect()
        camera.node_map.log.clear()
        driver.configure(LockInSettings(settle_s=0, burst_frames=6))
        writes = camera.node_map.writes()
        self.assertIn(("ChunkModeActive", True), writes)
        selected = [writes[k][1] for k, (name, _) in enumerate(writes)
                    if name == "ChunkSelector" and writes[k + 1] == ("ChunkEnable", True)]
        self.assertEqual(selected, ["PartCount", "PartType", "PartFrameNo"])
        self.assertIsNone(driver.part_chunks_problem)

    def test_chunk_enable_failure_is_a_warning_not_an_error(self):
        driver, _, camera = self._driver()
        driver.connect()
        camera.node_map.fail_writes["ChunkModeActive"] = RuntimeError("not writable")
        with self.assertLogs("hardware.lockin_camera.heliCam_c4", "WARNING"):
            driver.configure(LockInSettings(settle_s=0, burst_frames=6))
        self.assertIn("not writable", driver.part_chunks_problem)

    def test_wrong_part_count_is_refused_and_says_what_arrived(self):
        frames, height, width = 6, 4, 5
        _, _, raw_i, raw_q = self._raw_burst(frames, height, width)
        parts, chunks = multipart(raw_i, raw_q, "planar")
        cases = {
            "two parts missing": (parts[:-2], chunks[:-2],
                                  r"expected 2 x 6 = 12 parts.*received 10 part\(s\): "
                                  r"10 x \(4, 5\)"),
            "old 2-part assumption": ([raw_i.ravel(), raw_q.ravel()], None,
                                      r"expected 2 x 6 = 12 parts.*received 2 part\(s\): "
                                      r"2 x \(120,\)"),
        }
        for label, (bad_parts, bad_chunks, pattern) in cases.items():
            with self.subTest(label):
                driver, camera = self._burst(bad_parts, bad_chunks)
                with self.assertRaisesRegex(LockInCameraError, pattern), \
                        self.assertLogs("hardware.lockin_camera.heliCam_c4", "ERROR"):
                    driver.acquire_burst()
                self.assertEqual(camera.calls[-1], "stop")

    def test_wrong_part_shape_is_refused(self):
        frames, height, width = 6, 4, 5
        _, _, raw_i, raw_q = self._raw_burst(frames, height, width)
        parts, chunks = multipart(raw_i, raw_q, "planar")
        parts[3] = parts[3][:, :4]
        driver, _ = self._burst(parts, chunks)
        with self.assertRaisesRegex(LockInCameraError,
                                    r"part 3 has shape \(4, 4\).*expected 4 x 5"), \
                self.assertLogs("hardware.lockin_camera.heliCam_c4", "ERROR"):
            driver.acquire_burst()

    def test_inconsistent_metadata_is_refused(self):
        frames, height, width = 6, 4, 5
        _, _, raw_i, raw_q = self._raw_burst(frames, height, width)
        parts, chunks = multipart(raw_i, raw_q, "planar")
        # chunks: I0..I5 at 0..5, Q0..Q5 at 6..11
        cases = {
            "seven I, five Q": (chunks[:6] + [("I", 6)] + chunks[7:], r"ChunkPartType"),
            "unknown type": ([("Surface", 0)] + chunks[1:], r"'Surface'"),
            "repeated frame": (chunks[:5] + [("I", 0)] + chunks[6:], r"appear twice"),
            "I/Q frames differ": (chunks[:6] + [("Q", 9)] + chunks[7:], r"different frame"),
        }
        for label, (bad, pattern) in cases.items():
            with self.subTest(label):
                driver, _ = self._burst(parts, bad)
                with self.assertRaisesRegex(LockInCameraError, pattern), \
                        self.assertLogs("hardware.lockin_camera.heliCam_c4", "ERROR"):
                    driver.acquire_burst()

    def test_chunk_part_count_mismatch_is_refused(self):
        frames, height, width = 6, 4, 5
        _, _, raw_i, raw_q = self._raw_burst(frames, height, width)
        parts, chunks = multipart(raw_i, raw_q, "planar")
        driver, camera = self._burst(parts, chunks)
        camera.node_map.chunk_part_count = 2
        with self.assertRaisesRegex(LockInCameraError, r"reports 2 \(ChunkPartCount\)"):
            driver.acquire_burst()
        self.assertEqual(camera.calls[-1], "stop")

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
