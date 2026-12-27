"""Heliotis heliCam C4 lock-in camera over GenICam/GenTL (Harvesters).

Every GenICam access of the app is in this class. It follows Heliotis's
c4DemodSimple.py / c4DemodAdvanced.ipynb (C4Utility 1.11.0) and what was
found commissioning SN 145066 on setup-2 (2026-12-03):

- Only the Heliotis producer diaphus.cti is loaded (config ctiFile, else
  DIAPHUS_GENTL64_FILE), never every producer on GENICAM_GENTL64_PATH
  (which also lists the Andor's BitFlow grabber).
- Native frame 512 x 542 (Width x Height): arrays [frame, 542, 512].
- A burst arrives as ONE multi-part buffer with 2 x N_frames Mono16 parts
  (one per channel and frame), not 2 parts. Each part's channel and frame
  number are read from the chunk data (ChunkPartType, ChunkPartFrameNo,
  enabled in configure()) and the parts ordered by them; see
  hardware/lockin_camera/burst.py::assemble_iq(). Values are converted with
  "% 2**15 // 4" to 10 bit.
- With an External reference, LockInActualReferenceFrequency and FrameRate
  return target x (1 + deviation), NOT measured values: they can't confirm
  that a reference is present. They are reported as upper limits. Without a
  reference the camera waits and fetch() times out.
- Only one client may own the camera (close heliViewer first).
- LockInReferenceFrequencyScaler is written in every mode: DivideBy4 for
  quarter-period triggering (the reference on FI2 runs at 4 x f_ref; the
  target frequency stays 1 x f_ref; RecordingStart on FI3, RisingEdge),
  Off otherwise, so a previous session (heliViewer) can't leave DivideBy4
  set. LockInReferenceTimeShift (µs) is written in every mode too.

Thread rule: every public method takes the driver's lock, so calls from the
GUI thread and a burst worker never interleave on the node map.
"""

from __future__ import annotations

import logging
import os
import threading
import time

import numpy as np

from hardware.lockin_camera.burst import (
    LockInBurst,
    PartInfo,
    assemble_iq,
    part_layout_text,
)
from hardware.lockin_camera.settings import (
    LED_NODES,
    LedSettings,
    LockInCameraError,
    LockInSettings,
    LockInTimeout,
    NodeLimits,
    RECORDING_TRIGGER_READ_BACK,
    RECORDING_TRIGGER_REQUESTED,
    no_reference_message,
    recording_trigger_text,
    reference_text,
    triggering_text,
    validate,
    validate_led,
    is_invalid_handle,
)

LOGGER = logging.getLogger(__name__)

CTI_ENV = "DIAPHUS_GENTL64_FILE"
# Frames without information are discarded only for firmware <= 1.9.2
# (Heliotis examples); ours is 1.11.0.
_DISCARD_FIRMWARE = (1, 9, 2)

# How read-back values are to be read (also written into metadata).
EXACT = "exact (configured)"
UPPER_LIMIT = ("upper limit, not measured: target x (1 + deviation) "
               "with an External reference")

MODULATION_MODE_NODE = "SignalGeneratorModulationMode"
# GenICam EAccessMode values that allow a write (WO = 2, RW = 4).
_WRITABLE_ACCESS_MODES = (2, 4)


def node_writable(node):
    """False if *node* reports an access mode that can't be written; True
    if writable or if it reports none (the write then decides)."""
    for target in (node, getattr(node, "node", None)):
        getter = getattr(target, "get_access_mode", None)
        if callable(getter):
            try:
                return int(getter()) in _WRITABLE_ACCESS_MODES
            except Exception:
                return False
    return True


def read_node_limits(node) -> NodeLimits:
    """min / max (and the increment, if the node has one) of a numeric node.
    Raises if min or max can't be read."""
    minimum, maximum = float(node.min), float(node.max)
    increment = None
    try:
        value = node.inc
        increment = float(value) if value else None
    except Exception:  # float nodes without an increment raise
        increment = None
    return NodeLimits(minimum, maximum, increment)


def led_state_text(state: dict) -> str:
    """"ModulationMode Off (read back)" etc., for logs and the window."""
    mode = state.get("modulation_mode")
    text = f"ModulationMode {mode if mode is not None else '?'} (read back)"
    if state.get("residual_amplitude_percent") is not None:
        text += (f", residual modulation {state['residual_amplitude_percent']:g} % "
                 f"(the amplitude minimum; {state.get('problem')})")
    return text


def _version_tuple(text):
    parts = []
    for piece in str(text).split("."):
        digits = "".join(ch for ch in piece if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts)


def discard_frames_for(firmware):
    try:
        return 0 if _version_tuple(firmware) > _DISCARD_FIRMWARE else 2
    except Exception:
        return 0


def _is_timeout(error):
    return "timeout" in type(error).__name__.lower()


def _default_harvester():
    from harvesters.core import Harvester  # lazy: tests and --sim don't need it

    return Harvester()


class HeliCamC4:
    """The real camera. See hardware/lockin_camera/sim_lockin_camera.py for
    the simulator with the same methods."""

    def __init__(self, serial_number=None, cti_file=None, ip_address=None,
                 harvester_factory=None, defaults=None):
        self.serial_number = None if serial_number is None else str(serial_number)
        self.cti_file = cti_file
        self.ip_address = ip_address
        self._harvester_factory = harvester_factory or _default_harvester
        self.defaults = LockInSettings.from_config(defaults)
        self._lock = threading.RLock()
        self._harvester = None
        self._camera = None
        self._acquiring = False
        self.identity = {}
        self.settings = None          # the last LockInSettings written
        self.read_back = {}
        # Why part chunk data couldn't be enabled (None: enabled).
        self.part_chunks_problem = None
        # Ranges of the LED generator nodes, read at connect
        # ({LedSettings field: NodeLimits}; a field whose node can't report
        # its range is missing), and the LED generator's state after the last
        # LED write: modulation_mode (read back), residual_amplitude_percent
        # (not None when ModulationMode could not be switched off and the
        # amplitude minimum was used instead), problem.
        self.led_limits = {}
        self.led_state = {}
        self.close_problems = []
        self.closed = False
        # Set when the GenTL handle became invalid (is_invalid_handle()); the
        # next device call releases and reopens the camera first
        # (_recover_if_needed()). reconnects counts the reopens.
        self.needs_reconnect = None       # the error text, or None
        self.reconnects = 0
        self._settings_to_restore = None

    # ---------------------------------------------------------------
    # connection
    # ---------------------------------------------------------------

    @property
    def connected(self):
        return self._camera is not None

    def _node_map(self):
        if self._camera is None:
            raise LockInCameraError("Lock-in camera is not connected")
        return self._camera.remote_device.node_map

    def _resolve_cti(self):
        path = self.cti_file or os.environ.get(CTI_ENV)
        if not path:
            raise LockInCameraError(
                f"No GenTL producer: set lockInCamera.ctiFile or {CTI_ENV} "
                "(the C4Utility installer sets it)")
        if not os.path.isfile(path):
            raise LockInCameraError(f"GenTL producer not found: {path}")
        return path

    def connect(self):
        with self._lock:
            if self._camera is not None:
                return
            cti = self._resolve_cti()
            harvester = self._harvester_factory()
            self._harvester = harvester
            try:
                harvester.add_file(cti)          # ONLY diaphus.cti
                harvester.update()
                index = self._select_device(list(harvester.device_info_list))
                try:
                    self._camera = harvester.create(index)
                except Exception as error:
                    raise LockInCameraError(
                        "Lock-in camera found but could not be opened: close "
                        "heliViewer (only one client may own the camera); if "
                        f"TCP error 10061 persists, power-cycle it. ({error!r})"
                    ) from error
                self._read_identity()
                nm = self._node_map()
                nm.DeviceOperationMode.value = "LockInCam"
                nm.Scan3dExtractionMethod.value = "rawIQ"
                # A previous client (heliViewer) may have left the LED test
                # generator running.
                self._led_off(nm)
                self.led_limits = self._read_led_limits(nm)
            except Exception:
                self._release_quietly()
                raise
            self.closed = False
            LOGGER.debug("Connected: %s", self.identity)

    def _recover_if_needed(self):
        """Release and reopen the camera if its handle became invalid (see
        needs_reconnect). Returns the settings that were configured before
        (to be written again), or None if nothing was done. A failed reopen
        raises LockInCameraError and is tried again at the next call."""
        if not self.needs_reconnect:
            return None
        reason = self.needs_reconnect
        # Kept across a failed attempt (settings is cleared by the first).
        previous = self.settings if self.settings is not None else self._settings_to_restore
        self._settings_to_restore = previous
        LOGGER.warning("Lock-in camera: releasing and reconnecting (handle invalid after: %s)",
                       reason)
        self._release_quietly()
        self.settings = None
        self.read_back = {}
        try:
            self.connect()
        except Exception as error:
            LOGGER.error("Lock-in camera reconnect failed: %r", error)
            raise LockInCameraError(
                f"The lock-in camera's connection was lost ({reason}) and reconnecting "
                f"failed: {error}. Check its network link (power-cycle it if needed); the "
                "next action tries again.") from error
        self.needs_reconnect = None
        self._settings_to_restore = None
        self.reconnects += 1
        LOGGER.warning("Lock-in camera reconnected (%d since start): %s", self.reconnects,
                       self.identity_text())
        return previous

    def _mark_invalid_handle(self, error, when):
        self.needs_reconnect = f"{when}: {error!r}"
        LOGGER.error("Lock-in camera handle invalid (%s: %r): the camera will be released "
                     "and reconnected before the next action", when, error)

    def _select_device(self, infos):
        if not infos:
            raise LockInCameraError(
                "No lock-in camera found via diaphus.cti (camera on? network "
                f"adapter for {self.ip_address or 'the camera'} up? heliViewer closed?)")
        for index, info in enumerate(infos):
            LOGGER.debug("GenTL device [%d]: model=%s serial=%s id=%s", index,
                         getattr(info, "model", "?"), getattr(info, "serial_number", "?"),
                         getattr(info, "id_", "?"))
        if self.serial_number is None:
            return 0
        for index, info in enumerate(infos):
            if str(getattr(info, "serial_number", "")).strip() == self.serial_number:
                return index
        if len(infos) == 1:
            LOGGER.warning("Lock-in camera serial %s not found; opening the only "
                           "device found (serial %s)", self.serial_number,
                           getattr(infos[0], "serial_number", "?"))
            return 0
        raise LockInCameraError(
            f"Lock-in camera serial {self.serial_number} not among "
            f"{[getattr(i, 'serial_number', '?') for i in infos]}")

    def _read_identity(self):
        nm = self._node_map()
        ident = {}
        for key, node in (("model", "DeviceModelName"), ("sensor", "SensorName"),
                          ("firmware", "DeviceFirmwareVersion"),
                          ("serial", "DeviceSerialNumber"),
                          ("width", "Width"), ("height", "Height")):
            try:
                ident[key] = getattr(nm, node).value
            except Exception as error:
                ident[key] = None
                LOGGER.debug("Could not read %s: %r", node, error)
        self.identity = ident

    def identity_text(self):
        i = self.identity
        parts = [str(i.get("model") or "heliCam C4")]
        if i.get("sensor"):
            parts.append(str(i["sensor"]))
        text = " ".join(parts)
        if i.get("serial"):
            text += f" SN {i['serial']}"
        if i.get("firmware"):
            text += f", fw {i['firmware']}"
        return text

    # ---------------------------------------------------------------
    # configuration
    # ---------------------------------------------------------------

    def configure(self, settings: LockInSettings, context=None) -> dict:
        """Write *settings* in a fixed order, wait settle_s, read back.

        *context* (text) is appended to the INFO configure line.
        Returns the read-back dict (also kept as self.read_back). Refuses
        (ValueError) before writing anything if a setting is out of range
        or would exceed the frame rate."""
        validate(settings)
        validate_led(settings.led, self.led_limits)
        with self._lock:
            self._recover_if_needed()
            nm = self._node_map()
            writes = []

            def put(name, value):
                getattr(nm, name).value = value
                writes.append((name, value))

            put("TriggerSelector", "RecordingStart")
            if settings.recording_trigger:
                put("TriggerMode", "On")
                put("TriggerSource", settings.recording_trigger)
                put("TriggerActivation", "RisingEdge")
            else:
                put("TriggerMode", "Off")
            put("TriggerSelector", "FrameStart")
            put("TriggerMode", "On")
            put("TriggerSource", "Software")
            put("DeviceOperationMode", "LockInCam")
            put("Scan3dExtractionMethod", "rawIQ")
            put("LockInSensitivity", float(settings.sensitivity))
            put("LockInTargetTimeConstantNPeriods", int(settings.n_periods))
            try:  # firmware > 1.9.2 only
                put("LockInTargetBlankDurationNPeriods", int(settings.blank_periods))
            except Exception as error:
                if settings.blank_periods:
                    raise
                LOGGER.debug("Blank periods not writable: %r", error)
            put("LockInCoupling", settings.coupling)
            put("LockInExpectedFrequencyDeviation", int(settings.expected_deviation_percent))
            # Must be set accurately even with an external reference.
            put("LockInTargetReferenceFrequency", float(settings.reference_frequency_hz))
            put("AcquisitionBurstFrameCount", int(settings.burst_frames))
            put("LockInReferenceSourceType", settings.reference_source)
            if settings.external:
                put("LockInReferenceFrequencyScaler", settings.scaler)
                put("LockInReferenceSourceSignal", settings.reference_input)
            else:
                # Not used with an Internal reference, but a previous client may
                # have left DivideBy4 set: reset it where the camera allows.
                try:
                    put("LockInReferenceFrequencyScaler", settings.scaler)
                except Exception as error:
                    LOGGER.warning("Lock-in camera: LockInReferenceFrequencyScaler = Off not "
                                   "writable with an Internal reference (%r)", error)
            try:
                put("LockInReferenceTimeShift", float(settings.time_shift_us))
            except Exception as error:
                if settings.time_shift_us:
                    raise
                LOGGER.warning("Lock-in camera: LockInReferenceTimeShift = 0 not writable "
                               "(%r)", error)
            self._enable_part_chunks(put)
            self._apply_led(nm, settings.led)
            LOGGER.debug("Lock-in camera configured: %s", writes)
            self.settings = settings
            if settings.settle_s > 0:
                time.sleep(settings.settle_s)
            self.read_back = self._read_back(nm, settings)
            LOGGER.info("%s", configured_text(settings, self.read_back, context))
            return dict(self.read_back)

    def _enable_part_chunks(self, put):
        """Have every buffer carry each part's channel and frame number
        (ChunkPartType, ChunkPartFrameNo) and the part count. Not writable
        during acquisition, so done here. A failure is a warning: bursts then
        fall back to the Heliotis example layout, labelled as assumed."""
        try:
            put("ChunkModeActive", True)
            for selector in ("PartCount", "PartType", "PartFrameNo"):
                put("ChunkSelector", selector)
                put("ChunkEnable", True)
        except Exception as error:
            self.part_chunks_problem = f"chunk data could not be enabled: {error!r}"
            LOGGER.warning("Lock-in camera: %s; the I/Q order of burst parts will be "
                           "assumed, not read", self.part_chunks_problem)
        else:
            self.part_chunks_problem = None

    @staticmethod
    def _part_info(nm, count):
        """(list of PartInfo, None) from the fetched buffer's chunk data, or
        (None, reason) if it can't be read. Must be called while the buffer
        is held (inside fetch()). Raises LockInCameraError if the chunk data
        reports a different part count than the buffer has."""
        try:
            reported = int(nm.ChunkPartCount.value)
        except Exception:
            reported = None
        if reported is not None and reported != count:
            raise LockInCameraError(
                f"Lock-in burst: the buffer has {count} parts but its chunk data "
                f"reports {reported} (ChunkPartCount)")
        infos = []
        try:
            for index in range(count):
                nm.ChunkPartSelector.value = index
                infos.append(PartInfo(str(nm.ChunkPartType.value).strip(),
                                      int(nm.ChunkPartFrameNo.value)))
        except Exception as error:
            return None, f"part {len(infos)} metadata not readable: {error!r}"
        return infos, None

    def _read_back(self, nm, settings):
        def value(name):
            try:
                return getattr(nm, name).value
            except Exception:
                return None

        kind = UPPER_LIMIT if settings.external else EXACT
        rb = {
            "reference_frequency_hz": value("LockInActualReferenceFrequency"),
            "reference_frequency_kind": kind,
            "frame_rate_hz": value("FrameRate"),
            "frame_rate_kind": kind,
            "n_periods": value("LockInActualTimeConstantNPeriods"),
            "blank_periods": value("LockInActualBlankDurationNPeriods"),
            "burst_frames": value("AcquisitionBurstFrameCount"),
            "sensitivity": value("LockInSensitivity"),
            "coupling": value("LockInCoupling"),
            "reference_source": value("LockInReferenceSourceType"),
            "reference_input": value("LockInReferenceSourceSignal") if settings.external else None,
            "expected_deviation_percent": value("LockInExpectedFrequencyDeviation"),
            "temperatures_c": self._temperatures(nm),
            "led_modulation_mode": self.led_state.get("modulation_mode"),
            "led_residual_amplitude_percent": self.led_state.get("residual_amplitude_percent"),
        }
        rb.update(self._read_recording_nodes(nm))
        rb["recording_trigger"], rb["recording_trigger_kind"] = \
            self._read_recording_trigger(nm, settings.recording_trigger)
        rb["reference_frequency_scaler"] = value("LockInReferenceFrequencyScaler")
        rb["reference_time_shift_us"] = value("LockInReferenceTimeShift")
        rb.update(quarter_period_read_back(settings))
        if rb["reference_frequency_scaler"] not in (None, settings.scaler):
            LOGGER.warning("Lock-in camera: LockInReferenceFrequencyScaler reads %s, %s was "
                           "written", rb["reference_frequency_scaler"], settings.scaler)
        if settings.external and rb["reference_frequency_hz"] is not None:
            LOGGER.debug("External reference: LockInActualReferenceFrequency %.1f Hz "
                         "is an upper limit (target x (1 + deviation)), not a measurement",
                         rb["reference_frequency_hz"])
        return rb

    @staticmethod
    def _read_recording_nodes(nm):
        """TriggerMode / TriggerSource / TriggerActivation with TriggerSelector
        RecordingStart, as the camera reports them (None where unreadable).
        Leaves TriggerSelector at FrameStart."""
        values = {}
        try:
            nm.TriggerSelector.value = "RecordingStart"
            for key, node in (("recording_trigger_mode", "TriggerMode"),
                              ("recording_trigger_source", "TriggerSource"),
                              ("recording_trigger_activation", "TriggerActivation")):
                try:
                    raw = getattr(nm, node).value
                    values[key] = None if raw is None else str(raw).strip()
                except Exception as error:
                    values[key] = None
                    LOGGER.debug("%s[RecordingStart] not readable: %r", node, error)
        except Exception as error:
            LOGGER.debug("TriggerSelector RecordingStart not selectable: %r", error)
            values = {"recording_trigger_mode": None, "recording_trigger_source": None,
                      "recording_trigger_activation": None}
        finally:
            try:
                nm.TriggerSelector.value = "FrameStart"
            except Exception as error:
                LOGGER.debug("TriggerSelector back to FrameStart failed: %r", error)
        return values

    @staticmethod
    def _read_recording_trigger(nm, requested):
        """(input or None for Off, kind) of the RecordingStart trigger as the
        camera reports it (TriggerMode / TriggerSource with TriggerSelector
        RecordingStart). If it can't be read: (requested, "requested"). A
        read-back that differs from the request is a warning. Leaves
        TriggerSelector at FrameStart, as configure() did."""
        try:
            nm.TriggerSelector.value = "RecordingStart"
            mode = str(nm.TriggerMode.value).strip()
            if mode == "Off":
                value = None
            elif mode == "On":
                value = str(nm.TriggerSource.value).strip()
            else:
                raise ValueError(f"TriggerMode {mode!r}")
        except Exception as error:
            LOGGER.warning("Lock-in camera: recording trigger not readable (%r); "
                           "recording the requested value (%s)", error, requested or "off")
            return requested, RECORDING_TRIGGER_REQUESTED
        finally:
            try:
                nm.TriggerSelector.value = "FrameStart"
            except Exception as error:
                LOGGER.debug("TriggerSelector back to FrameStart failed: %r", error)
        if value != requested:
            LOGGER.warning("Lock-in camera: recording trigger reads %s, %s was requested",
                           value or "off", requested or "off")
        return value, RECORDING_TRIGGER_READ_BACK

    def _temperatures(self, nm):
        temps = {}
        try:
            entries = [entry.symbolic for entry in nm.DeviceTemperatureSelector.entries]
        except Exception:
            entries = []
        for name in entries:
            try:
                nm.DeviceTemperatureSelector.value = name
                temps[name] = float(nm.DeviceTemperature.value)
            except Exception as error:
                LOGGER.debug("Temperature %s not readable: %r", name, error)
        if not entries:
            try:
                temps["Device"] = float(nm.DeviceTemperature.value)
            except Exception:
                pass
        return temps

    def read_temperatures(self):
        with self._lock:
            self._recover_if_needed()
            return self._temperatures(self._node_map())

    # ---------------------------------------------------------------
    # LED test module (commissioning)
    # ---------------------------------------------------------------

    @staticmethod
    def _read_led_limits(nm):
        """{LedSettings field: NodeLimits} of the LED generator nodes."""
        limits = {}
        for field_name, node_name in LED_NODES.items():
            try:
                limits[field_name] = read_node_limits(getattr(nm, node_name))
            except Exception as error:
                LOGGER.debug("Range of %s not readable: %r", node_name, error)
        if limits:
            LOGGER.debug("LED generator ranges: %s", limits)
        return limits

    @staticmethod
    def _read_modulation_mode(nm):
        try:
            return str(getattr(nm, MODULATION_MODE_NODE).value)
        except Exception as error:
            LOGGER.debug("%s not readable: %r", MODULATION_MODE_NODE, error)
            return None

    def led_modulation_mode(self):
        """SignalGeneratorModulationMode as the camera reports it (None if
        unreadable)."""
        with self._lock:
            return self._read_modulation_mode(self._node_map())

    @staticmethod
    def _switch_modulation_off(nm):
        """ModulationMode Off; None, or why it was not possible."""
        try:
            node = getattr(nm, MODULATION_MODE_NODE)
        except Exception as error:
            return f"{MODULATION_MODE_NODE} not available ({error!r})"
        if not node_writable(node):
            return f"{MODULATION_MODE_NODE} not writable"
        try:
            node.value = "Off"
        except Exception as error:
            return f"writing {MODULATION_MODE_NODE} = Off failed ({error!r})"
        return None

    @staticmethod
    def _switch_modulation_on(nm):
        """ModulationMode On. A missing or read-only mode node is logged, not
        an error: the camera then modulates or not as it does by itself."""
        try:
            node = getattr(nm, MODULATION_MODE_NODE)
        except Exception as error:
            LOGGER.debug("%s not available: %r", MODULATION_MODE_NODE, error)
            return
        if not node_writable(node):
            LOGGER.debug("%s not writable; left as it is", MODULATION_MODE_NODE)
            return
        node.value = "On"

    def _amplitude_minimum(self, nm):
        try:
            return read_node_limits(nm.SignalGeneratorAmplitude).minimum
        except Exception as error:
            cached = self.led_limits.get("amplitude_percent")
            if cached is not None:
                return cached.minimum
            raise LockInCameraError(
                "The LED modulation could not be switched off and the amplitude "
                f"minimum is unknown ({error!r})") from error

    def _apply_led(self, nm, led: LedSettings):
        """Write the LED generator. With led.modulation False: offset and
        frequency only, ModulationMode Off (the amplitude is not written; the
        camera refuses anything below its minimum, 1 %). If ModulationMode
        can't be switched off, the amplitude node's minimum is written with
        the modulation On and the residual is recorded in led_state, with a
        warning. Refuses (ValueError) values outside the node ranges read at
        connect, before writing anything."""
        if not led.enabled:
            self._led_off(nm)
            self.led_state = {"modulation_mode": self._read_modulation_mode(nm),
                              "residual_amplitude_percent": None, "problem": None}
            return dict(self.led_state)
        validate_led(led, self.led_limits)
        residual = problem = None
        nm.SignalGeneratorOffset.value = float(led.offset_percent)
        if led.modulation:
            nm.SignalGeneratorAmplitude.value = float(led.amplitude_percent)
        nm.LightControllerSelector.value = "LightController0"
        if led.modulation:
            self._switch_modulation_on(nm)
        else:
            problem = self._switch_modulation_off(nm)
            if problem:
                residual = self._amplitude_minimum(nm)
                nm.SignalGeneratorAmplitude.value = float(residual)
                self._switch_modulation_on(nm)
        nm.SignalGeneratorFrequency.value = float(led.frequency_hz)
        nm.LightControllerSource.value = "SignalGenerator"
        self.led_state = {"modulation_mode": self._read_modulation_mode(nm),
                          "residual_amplitude_percent": residual, "problem": problem}
        LOGGER.info("LED generator: %s, offset %g %%, %g Hz%s", led_state_text(self.led_state),
                    led.offset_percent, led.frequency_hz,
                    f", amplitude {led.amplitude_percent:g} %" if led.modulation else "")
        if residual is not None:
            LOGGER.warning("LED modulation could not be switched off (%s); the amplitude "
                           "minimum %g %% is used, so a residual modulation remains",
                           problem, residual)
        return dict(self.led_state)

    @staticmethod
    def _led_off(nm):
        """LED generator off (LightControllerSource=Off). Problems are
        logged, never raised: the features are optional per firmware."""
        ok = True
        for name, value in (("LightControllerSelector", "LightController0"),
                            ("SignalGeneratorModulationMode", "Off"),
                            ("LightControllerSource", "Off")):
            try:
                getattr(nm, name).value = value
            except Exception as error:
                ok = False
                LOGGER.debug("LED off: %s=%s failed: %r", name, value, error)
        return ok

    def set_led(self, led: LedSettings):
        """Write the LED generator (see _apply_led); returns led_state."""
        validate_led(led, self.led_limits)
        with self._lock:
            self._recover_if_needed()
            return self._apply_led(self._node_map(), led)

    def led_off(self):
        with self._lock:
            self._recover_if_needed()
            return self._led_off(self._node_map())

    # ---------------------------------------------------------------
    # acquisition
    # ---------------------------------------------------------------

    def acquire_burst(self, timeout_s=None) -> LockInBurst:
        """One burst: start, software FrameStart, fetch, convert, stop.

        Raises LockInTimeout if nothing arrives within *timeout_s* (default:
        the configured fetch timeout); in External mode the message asks
        whether the reference is present."""
        with self._lock:
            previous = self._recover_if_needed()
            if previous is not None:
                # Reopened after an invalid handle: write the same settings
                # again before the burst.
                self.configure(previous, context="again after reconnecting")
            settings = self.settings
            if settings is None:
                raise LockInCameraError("Configure the lock-in camera before a burst")
            timeout_s = float(timeout_s or settings.fetch_timeout_s)
            nm = self._node_map()
            frames = int(nm.AcquisitionBurstFrameCount.value)
            shape = (frames, int(nm.Height.value), int(nm.Width.value))
            try:
                self._camera.start()
            except Exception as error:
                if is_invalid_handle(error):
                    self._mark_invalid_handle(error, "burst start")
                raise
            self._acquiring = True
            started = time.perf_counter()
            try:
                nm.TriggerSelector.value = "FrameStart"
                nm.TriggerSoftware.execute()
                try:
                    with self._camera.fetch(timeout=timeout_s) as buffer:
                        components = list(buffer.payload.components)
                        raw = [None if c is None else np.array(c.data, copy=True)
                               for c in components]
                        part_info, missing = self._part_info(nm, len(raw))
                except Exception as error:
                    if _is_timeout(error):
                        message = no_reference_message(settings, timeout_s)
                        LOGGER.warning("Lock-in burst: %s", message)
                        raise LockInTimeout(message) from error
                    if is_invalid_handle(error):
                        self._mark_invalid_handle(error, "burst fetch")
                    raise
            finally:
                try:
                    self._camera.stop()
                except Exception as error:
                    LOGGER.error("Lock-in camera stop after a burst failed: %r", error)
                    if is_invalid_handle(error):
                        self._mark_invalid_handle(error, "stop after a burst")
                self._acquiring = False
            elapsed = time.perf_counter() - started
            if part_info is None:
                LOGGER.warning("Lock-in burst: no part metadata (%s); I/Q order assumed "
                               "from the Heliotis examples, not read",
                               missing if not self.part_chunks_problem
                               else self.part_chunks_problem)
            try:
                i, q, layout, raw_max = assemble_iq(raw, *shape, part_info=part_info)
            except LockInCameraError as error:
                LOGGER.error("%s", error)
                raise
            LOGGER.debug("Lock-in burst parts: %s", part_layout_text(layout))
            discard = discard_frames_for(self.identity.get("firmware"))
            if discard:
                i, q = i[discard:], q[discard:]
            LOGGER.debug("Lock-in burst %s in %.3f s", i.shape, elapsed)
            return LockInBurst(i=i, q=q, acquire_s=elapsed, frames_discarded=discard,
                               settings=settings.to_dict(), read_back=dict(self.read_back),
                               raw_max=raw_max, part_layout=layout)

    # ---------------------------------------------------------------
    # release
    # ---------------------------------------------------------------

    def _release_quietly(self):
        camera, harvester = self._camera, self._harvester
        self._camera = self._harvester = None
        for step in (lambda: camera and camera.destroy(),
                     lambda: harvester and harvester.reset()):
            try:
                step()
            except Exception:
                LOGGER.debug("Release after a failed connect", exc_info=True)

    def close(self):
        """Stop acquisition, LED off, destroy the device, reset Harvesters.
        Each step is logged and the next still runs; a second close() does
        nothing. HardwareManager bounds it at shutdown."""
        with self._lock:
            if self.closed or (self._camera is None and self._harvester is None):
                self.closed = True
                return
            self.close_problems = []
            camera, harvester = self._camera, self._harvester
            steps = []
            if camera is not None:
                steps += [("stop", camera.stop),
                          ("LED off", lambda: self._led_off(camera.remote_device.node_map)),
                          ("destroy", camera.destroy)]
            if harvester is not None:
                steps.append(("harvester reset", harvester.reset))
            for name, step in steps:
                try:
                    step()
                except Exception as error:
                    LOGGER.error("Lock-in camera close: %s failed: %r", name, error)
                    self.close_problems.append(f"{name} failed: {error}")
            self._camera = self._harvester = None
            self._acquiring = False
            self.closed = True
            LOGGER.debug("Lock-in camera closed")


def quarter_period_read_back(settings: LockInSettings) -> dict:
    """The quarter-period keys of a read-back dict. N and t_off belong to the
    Pulse Streamer's start trigger, not the camera: they are the requested
    values ("start_trigger_kind")."""
    q = settings.quarter_period
    return {
        "quarter_period": bool(q.enabled),
        "start_trigger_divider": int(q.divider) if q.enabled else None,
        "start_trigger_offset_ns": int(q.offset_ns) if q.enabled else None,
        "start_trigger_kind": ("requested (Pulse Streamer lockInStartTrigger -> FI3)"
                               if q.enabled else None),
    }


def configured_text(settings: LockInSettings, rb: dict, context=None) -> str:
    """The INFO line logged on every configure (driver and simulator).
    *context*: what else the caller set up for this burst, appended (the
    Lock-in Camera window passes the MW chop state)."""
    return (f"Lock-in camera: {settings.reference_source} reference "
            f"{settings.reference_frequency_hz:g} Hz, {settings.n_periods} periods/frame, "
            f"{settings.burst_frames} frames, sensitivity {settings.sensitivity:g}, "
            f"{settings.coupling}; read back: {read_back_text(rb)}"
            + (f"; {context}" if context else ""))


def read_back_text(rb: dict) -> str:
    """One line for logs: values, with External-mode limits marked."""
    if not rb:
        return "nothing read back"
    limit = rb.get("reference_frequency_kind") == UPPER_LIMIT

    def num(v, fmt="{:g}"):
        return "?" if v is None else fmt.format(v)

    text = (f"f_ref {num(rb.get('reference_frequency_hz'), '{:.1f}')} Hz"
            f"{' (upper limit)' if limit else ''}, frame rate "
            f"{num(rb.get('frame_rate_hz'), '{:.1f}')}/s{' (upper limit)' if limit else ''}, "
            f"NP {num(rb.get('n_periods'))}, frames {num(rb.get('burst_frames'))}, "
            f"sensitivity {num(rb.get('sensitivity'))}, {rb.get('coupling') or '?'}, "
            f"{reference_text(rb)}, {recording_trigger_text(rb)}, {triggering_text(rb)}")
    temps = rb.get("temperatures_c") or {}
    if temps:
        text += ", " + ", ".join(f"{k} {v:.1f} °C" for k, v in temps.items())
    return text
