"""Simulated heliCam C4: same methods as HeliCamC4, no SDK.

What it models (enough to exercise the driver's callers and the Lock-in
Camera window, not the camera's physics):
- I and Q at FS/2 = 512 plus a seeded per-pixel fixed pattern, Gaussian
  noise, 10-bit rounding and clipping, and a few dead pixels reading 0 in
  every frame (as seen on the real sensor).
- The LED test module: with the LED generator on, a beat at
  f_ref - f_LED rotating in the I/Q plane, ~55 counts at sensitivity 0.05,
  10 % amplitude and 10 periods per frame (measured on the rig with the
  heliViewer starter config); scaled linearly with sensitivity, amplitude
  and periods per frame.
- The external reference: with reference_source "External" a burst needs
  the injected Pulse Streamer to be looping a reference on the lock-in
  reference channel; f_ref is then the loop's frequency. Without it the
  burst raises LockInTimeout, as the real camera's fetch() does.
- Read-back like the real camera: with an External reference the actual
  frequency and frame rate read target x (1 + deviation).
- Quarter-period triggering: with LockInReferenceFrequencyScaler DivideBy4
  the camera's f_ref is the reference channel's frequency / 4 (the
  quarter-period loop puts 4 x f_ref there). A recording trigger on an
  input waits for its Pulse Streamer channel (FI2 "lockInReference", FI3
  "lockInStartTrigger") to be looping, else LockInTimeout. The lock-in
  phase itself is not modelled.
- The LED generator nodes like the real camera's: ranges (amplitude 1-100 %,
  offset 0-100 %, frequency 1-135000 Hz; a write outside them raises the
  camera's OutOfRange error) and SignalGeneratorModulationMode, whose Off
  leaves only the constant offset (no modulation). With
  modulation_mode_writable=False the mode node is read-only "On", as for a
  camera without the node, so the driver's fallback can be tested.
  led_writes logs every LED node write.
- The NV response to the MW chop (framework/mw_chop.py), if a microwave
  source is injected: while the Pulse Streamer loop chops the "MW" channel
  and the SG386 RF is on, the fluorescence drops by a Lorentzian at
  SIM_NV_F0_HZ (FWHM SIM_NV_FWHM_HZ) during the MW-on half period, so the
  time-mean I/Q move by -D(f) along SIM_NV_PHASE_DEG (+180 deg with the
  chop at 180 deg). D peaks at SIM_NV_DEPTH_COUNTS at sensitivity 0.05 and
  10 periods per frame (scaled like the LED), times a Gaussian spot
  (SIM_NV_SPOT_FLOOR at the edges), so a ROI changes the result. Not a
  physical model: enough to test the lock-in ODMR sweep and its fit.
- The NV response to the FM lock-in (framework/fm_modulation.py): while the
  loop drives an analog output (A0 -> MOD IN) with +V in the first half
  period and -V in the second, the "MW" channel is held on and the SG386
  runs external FM (fm_active(): MODL 1, TYPE FM, MFNC external) with RF
  on, the carrier is f + FDEV x V in each half, and the time-mean I/Q move
  by -(D(f1) - D(f2)) along SIM_NV_PHASE_DEG (a dispersive curve, zero at
  SIM_NV_F0_HZ). A0 at 0 V (background) gives nothing.
- The buffer layout of the real camera: a burst is built as 2 x N Mono16
  parts (raw = 4 x the 10-bit value), all I frames then all Q frames, each
  with its chunk metadata (channel, frame number), and assembled by the
  driver's own assemble_iq(), so a layout bug shows up in --sim and tests.
"""

from __future__ import annotations

import logging
import threading
import time

import numpy as np

from hardware.lockin_camera.burst import LockInBurst, assemble_iq, planar_part_info
from hardware.pulse_streamer.loop_sequence import loop_signal_hz
from hardware.lockin_camera.heliCam_c4 import (
    EXACT, MODULATION_MODE_NODE, UPPER_LIMIT, configured_text, led_state_text,
    quarter_period_read_back,
)
from hardware.lockin_camera.settings import (
    FULL_SCALE,
    HALF_SCALE,
    RECORDING_TRIGGER_READ_BACK,
    SCALER_DIVIDE_BY_4,
    LedSettings,
    LockInCameraError,
    LockInSettings,
    is_invalid_handle,
    LockInTimeout,
    LED_NODES,
    NodeLimits,
    frame_periods,
    no_reference_message,
    validate,
    validate_led,
)

LOGGER = logging.getLogger(__name__)

SENSOR_SHAPE = (542, 512)          # (height, width), as the real S41U
REFERENCE_CHANNEL_NAME = "lockInReference"
DEFAULT_REFERENCE_CHANNEL = 4
# Longest the simulator waits before reporting a missing reference, so
# tests and --sim stay quick (the real camera waits the full timeout).
SIM_TIMEOUT_WAIT_S = 0.2
# NV response to the MW chop (see the module docstring).
SIM_NV_F0_HZ = 2.8714e9
SIM_NV_FWHM_HZ = 6e6
SIM_NV_DEPTH_COUNTS = 30.0
SIM_NV_PHASE_DEG = 30.0
SIM_NV_SPOT_FLOOR = 0.3
MW_CHANNEL_NAME = "MW"
# Which Pulse Streamer channel (by setupInfo.json name) drives each camera input.
INPUT_CHANNEL_NAMES = {"FI2": REFERENCE_CHANNEL_NAME, "FI3": "lockInStartTrigger"}
# The LED generator's node ranges (the real C4: SignalGeneratorAmplitude
# minimum 1 %, measured at the rig as an OutOfRangeException for 0).
SIM_LED_LIMITS = {
    "amplitude_percent": NodeLimits(1.0, 100.0),
    "offset_percent": NodeLimits(0.0, 100.0),
    "frequency_hz": NodeLimits(1.0, 135_000.0),
}
_NODE_FIELDS = {node: name for name, node in LED_NODES.items()}


class InvalidHandleException(Exception):
    """Stands in for genicam's InvalidHandleException (fault injection)."""


class SimLockInCamera:

    def __init__(self, pulse_streamer=None, channel_map=None, shape=SENSOR_SHAPE,
                 seed=1, defaults=None, noise_counts=2.0, fixed_pattern_counts=6.0,
                 dead_pixels=3, serial_number="sim", modulation_mode_writable=True,
                 microwave=None):
        self.pulse_streamer = pulse_streamer
        self.microwave = microwave
        self.channel_map = dict(channel_map or {})
        self.shape = tuple(shape)
        self.serial_number = serial_number
        self.defaults = LockInSettings.from_config(defaults)
        self.noise_counts = float(noise_counts)
        self._rng = np.random.default_rng(seed)
        self._fixed_pattern = self._rng.normal(0.0, fixed_pattern_counts, self.shape)
        flat = self._rng.choice(self.shape[0] * self.shape[1],
                                size=min(dead_pixels, self.shape[0] * self.shape[1]),
                                replace=False)
        self.dead_pixels = np.unravel_index(flat, self.shape)
        yy, xx = np.mgrid[0:self.shape[0], 0:self.shape[1]]
        sigma = max(self.shape) / 4.0
        spot = np.exp(-(((yy - self.shape[0] / 2) ** 2 + (xx - self.shape[1] / 2) ** 2)
                        / (2 * sigma ** 2)))
        self._nv_spot = SIM_NV_SPOT_FLOOR + (1 - SIM_NV_SPOT_FLOOR) * spot
        self._lock = threading.RLock()
        self._connected = False
        self.settings = None
        self.read_back = {}
        self.led = LedSettings()
        self.identity = {}
        self.closed = False
        self.close_problems = []
        self.bursts = 0
        self.led_limits = dict(SIM_LED_LIMITS)
        self.led_state = {}
        self.led_writes = []
        # Fault injection for tests (the rig, 2026-12-27): the next burst
        # times out (timeout_next_burst), and/or the stop after it fails with
        # an invalid GenTL handle (invalid_handle_on_stop). As the driver,
        # needs_reconnect then makes the next device call reconnect first.
        self.timeout_next_burst = False
        self.invalid_handle_on_stop = False
        self.needs_reconnect = None
        self.reconnects = 0
        self._settings_to_restore = None
        self.modulation_mode_writable = bool(modulation_mode_writable)
        # LED generator node values.
        self.led_nodes = {
            "SignalGeneratorAmplitude": 10.0, "SignalGeneratorOffset": 20.0,
            "SignalGeneratorFrequency": 1027.0, "LightControllerSource": "Off",
            MODULATION_MODE_NODE: "Off" if self.modulation_mode_writable else "On",
        }

    @property
    def connected(self):
        return self._connected

    @property
    def reference_channel(self):
        return self.channel_map.get(REFERENCE_CHANNEL_NAME, DEFAULT_REFERENCE_CHANNEL)

    def connect(self):
        with self._lock:
            self._connected = True
            self.closed = False
            self.led = LedSettings()
            self._led_generator_off()  # as the driver at connect
            self.identity = {"model": "heliCam C4 (simulated)", "sensor": "S41U (simulated)",
                             "firmware": "1.11.0", "serial": self.serial_number,
                             "width": self.shape[1], "height": self.shape[0]}
            LOGGER.debug("Connected (simulated)")

    def identity_text(self):
        return "simulated"

    def _check(self):
        if not self._connected:
            raise LockInCameraError("Lock-in camera is not connected")

    def _recover_if_needed(self):
        """As HeliCamC4._recover_if_needed(): reopen after an invalid handle;
        returns the settings configured before, or None."""
        if not self.needs_reconnect:
            return None
        reason = self.needs_reconnect
        # Kept across a failed attempt (settings is cleared by the first).
        previous = self.settings if self.settings is not None else self._settings_to_restore
        self._settings_to_restore = previous
        LOGGER.warning("Lock-in camera: releasing and reconnecting (handle invalid after: %s)",
                       reason)
        self._connected = False
        self.settings = None
        self.read_back = {}
        self.connect()
        self.needs_reconnect = None
        self._settings_to_restore = None
        self.reconnects += 1
        LOGGER.warning("Lock-in camera reconnected (%d since start): %s", self.reconnects,
                       self.identity_text())
        return previous

    def _stop_after_burst(self):
        """The driver's camera.stop() in acquire_burst()'s finally."""
        if not self.invalid_handle_on_stop:
            return
        self.invalid_handle_on_stop = False
        error = InvalidHandleException(
            "GenTL exception: Given handle does not support the operation. (Message from "
            "the source: WriteRemoteMemory failed! Error!) (ID: -1006)")
        LOGGER.error("Lock-in camera stop after a burst failed: %r", error)
        if is_invalid_handle(error):
            self.needs_reconnect = f"stop after a burst: {error!r}"
            LOGGER.error("Lock-in camera handle invalid (stop after a burst: %r): the camera "
                         "will be released and reconnected before the next action", error)

    def configure(self, settings: LockInSettings, context=None) -> dict:
        validate(settings)
        validate_led(settings.led, self.led_limits)
        with self._lock:
            self._recover_if_needed()
            self._check()
            self.settings = settings
            self._apply_led(settings.led)
            factor = (1 + settings.expected_deviation_percent / 100.0) if settings.external else 1.0
            f_actual = settings.reference_frequency_hz * factor
            kind = UPPER_LIMIT if settings.external else EXACT
            self.read_back = {
                "reference_frequency_hz": f_actual,
                "reference_frequency_kind": kind,
                "frame_rate_hz": f_actual / frame_periods(settings),
                "frame_rate_kind": kind,
                "n_periods": settings.n_periods,
                "blank_periods": settings.blank_periods,
                "burst_frames": settings.burst_frames,
                "sensitivity": settings.sensitivity,
                "coupling": settings.coupling,
                "reference_source": settings.reference_source,
                "reference_input": settings.reference_input if settings.external else None,
                "expected_deviation_percent": settings.expected_deviation_percent,
                # As the simulated camera reports it: what was written.
                "recording_trigger": settings.recording_trigger,
                "recording_trigger_kind": RECORDING_TRIGGER_READ_BACK,
                "recording_trigger_mode": "On" if settings.recording_trigger else "Off",
                "recording_trigger_source": settings.recording_trigger,
                "recording_trigger_activation": "RisingEdge" if settings.recording_trigger
                                                else None,
                "reference_frequency_scaler": settings.scaler,
                "reference_time_shift_us": float(settings.time_shift_us),
                **quarter_period_read_back(settings),
                "temperatures_c": {"Mainboard": 41.0, "Optic": 35.0},
                "led_modulation_mode": self.led_state.get("modulation_mode"),
                "led_residual_amplitude_percent":
                    self.led_state.get("residual_amplitude_percent"),
            }
            LOGGER.info("%s", configured_text(settings, self.read_back, context))
            return dict(self.read_back)

    def read_temperatures(self):
        return {"Mainboard": 41.0, "Optic": 35.0}

    # ---- LED generator nodes ----------------------------------------

    def _write(self, name, value):
        """One node write, refused like the real camera's."""
        field_name = _NODE_FIELDS.get(name)
        limit = self.led_limits.get(field_name) if field_name else None
        if limit is not None and not limit.contains(value):
            raise LockInCameraError(
                f"OutOfRangeException in node '{name}' while calling SetValue({value:g}): "
                f"Value {float(value):f} must be greater than or equal {limit.minimum:f} "
                f"and less than or equal {limit.maximum:f}")
        if name == MODULATION_MODE_NODE and not self.modulation_mode_writable:
            raise LockInCameraError(f"AccessException in node '{name}': not writable")
        self.led_nodes[name] = value
        self.led_writes.append((name, value))

    def led_modulation_mode(self):
        return self.led_nodes[MODULATION_MODE_NODE]

    def _apply_led(self, led: LedSettings):
        """As HeliCamC4._apply_led: modulation off = ModulationMode Off,
        amplitude not written; fallback to the amplitude minimum."""
        self.led = led
        if not led.enabled:
            self._led_generator_off()
            self.led_state = {"modulation_mode": self.led_modulation_mode(),
                              "residual_amplitude_percent": None, "problem": None}
            return dict(self.led_state)
        validate_led(led, self.led_limits)
        residual = problem = None
        self._write("SignalGeneratorOffset", float(led.offset_percent))
        if led.modulation:
            self._write("SignalGeneratorAmplitude", float(led.amplitude_percent))
            self._switch_modulation_on()
        else:
            try:
                self._write(MODULATION_MODE_NODE, "Off")
            except LockInCameraError as error:
                problem = f"{MODULATION_MODE_NODE} not writable ({error})"
                residual = self.led_limits["amplitude_percent"].minimum
                self._write("SignalGeneratorAmplitude", float(residual))
                self._switch_modulation_on()
        self._write("SignalGeneratorFrequency", float(led.frequency_hz))
        self._write("LightControllerSource", "SignalGenerator")
        self.led_state = {"modulation_mode": self.led_modulation_mode(),
                          "residual_amplitude_percent": residual, "problem": problem}
        LOGGER.info("LED generator (simulated): %s", led_state_text(self.led_state))
        if residual is not None:
            LOGGER.warning("LED modulation could not be switched off (%s); the amplitude "
                           "minimum %g %% is used, so a residual modulation remains",
                           problem, residual)
        return dict(self.led_state)

    def _switch_modulation_on(self):
        """As the driver: a read-only mode node is left as it is."""
        if self.modulation_mode_writable:
            self._write(MODULATION_MODE_NODE, "On")

    def _led_generator_off(self):
        if self.modulation_mode_writable:
            self.led_nodes[MODULATION_MODE_NODE] = "Off"
        self.led_nodes["LightControllerSource"] = "Off"

    def _modulation_amplitude(self):
        """The LED's modulation amplitude in % as the nodes stand (0 with the
        generator off or ModulationMode Off: only the constant offset)."""
        if (self.led_nodes["LightControllerSource"] != "SignalGenerator"
                or self.led_nodes[MODULATION_MODE_NODE] != "On"):
            return 0.0
        return float(self.led_nodes["SignalGeneratorAmplitude"])

    def set_led(self, led: LedSettings):
        validate_led(led, self.led_limits)
        with self._lock:
            self._recover_if_needed()
            self._check()
            return self._apply_led(led)

    def led_off(self):
        with self._lock:
            self._recover_if_needed()
            self.led = LedSettings(enabled=False)
            self._led_generator_off()
            return True

    def _loop(self):
        pulse = self.pulse_streamer
        return getattr(pulse, "loop", None) if pulse is not None else None

    def _external_reference_hz(self):
        """The camera's f_ref from the square wave the Pulse Streamer is
        looping on the reference channel (divided by 4 with the DivideBy4
        scaler), or None without one."""
        loop = self._loop()
        if not loop or self.reference_channel not in loop.get("channels", ()):
            return None
        signal = loop_signal_hz(loop)
        if self.settings is not None and self.settings.scaler == SCALER_DIVIDE_BY_4:
            return signal / 4.0
        return signal

    def _recording_trigger_missing(self):
        """The recording trigger's input if nothing is looping on its
        channel (the camera would wait for its edge), else None."""
        source = self.settings.recording_trigger if self.settings else None
        name = INPUT_CHANNEL_NAMES.get(source)
        if name is None:
            return None
        channel = self.channel_map.get(name)
        if name == REFERENCE_CHANNEL_NAME:
            channel = self.reference_channel
        loop = self._loop()
        if loop and channel is not None and channel in loop.get("channels", ()):
            return None
        return source

    def _mw_chop_phase(self):
        """0 / 180 (deg) while the loop chops the MW channel with RF on, else
        None."""
        pulse, microwave = self.pulse_streamer, self.microwave
        loop = getattr(pulse, "loop", None) if pulse is not None else None
        channel = self.channel_map.get(MW_CHANNEL_NAME)
        if not loop or microwave is None or channel not in loop.get("channels", ()):
            return None
        try:
            if not microwave.is_rf_on():
                return None
        except Exception:
            return None
        windows = loop.get("windows", {}).get(channel) or [(0, 0)]
        if sum(d for _s, d in windows) >= loop["period_ns"]:
            return None    # held on for the whole pass (FM mode): no chop
        return 0 if windows[0][0] == 0 else 180

    def _fm_frequencies(self):
        """(f1, f2): the carrier in the first and second half of a period
        while the loop drives the FM analog output with the MW switch on,
        RF on and external FM on the SG386; else None."""
        pulse, microwave = self.pulse_streamer, self.microwave
        loop = getattr(pulse, "loop", None) if pulse is not None else None
        channel = self.channel_map.get(MW_CHANNEL_NAME)
        if not loop or microwave is None or channel not in loop.get("channels", ()):
            return None
        analog = [w for w in (loop.get("analog") or {}).values() if w]
        fm_active = getattr(microwave, "fm_active", None)
        if not analog or not callable(fm_active):
            return None
        try:
            fdev = fm_active()
            if fdev is None or not microwave.is_rf_on():
                return None
            carrier = float(microwave.get_frequency())
        except Exception:
            return None
        windows = sorted(analog[0])
        first = windows[0][2] if windows[0][0] == 0 else 0.0
        second = windows[-1][2] if len(windows) > 1 else 0.0
        return carrier + fdev * first, carrier + fdev * second

    def nv_depth_counts(self, frequency_hz, settings):
        """D(f): the simulated drop of the time-mean signal (counts, spot
        centre) at *frequency_hz*."""
        scale = settings.sensitivity / 0.05 * settings.n_periods / 10.0
        x = (frequency_hz - SIM_NV_F0_HZ) / (SIM_NV_FWHM_HZ / 2)
        return SIM_NV_DEPTH_COUNTS * scale / (1 + x * x)

    def acquire_burst(self, timeout_s=None) -> LockInBurst:
        with self._lock:
            previous = self._recover_if_needed()
            if previous is not None:
                self.configure(previous, context="again after reconnecting")
            self._check()
            try:
                return self._acquire_burst(timeout_s)
            finally:
                self._stop_after_burst()

    def _acquire_burst(self, timeout_s=None) -> LockInBurst:
        with self._lock:
            settings = self.settings
            if settings is None:
                raise LockInCameraError("Configure the lock-in camera before a burst")
            timeout_s = float(timeout_s or settings.fetch_timeout_s)
            started = time.perf_counter()
            if self.timeout_next_burst:
                self.timeout_next_burst = False
                message = no_reference_message(settings, timeout_s)
                LOGGER.warning("Lock-in burst: %s", message)
                raise LockInTimeout(message)
            if settings.external:
                f_ref = self._external_reference_hz()
                if f_ref is None:
                    time.sleep(min(timeout_s, SIM_TIMEOUT_WAIT_S))
                    raise LockInTimeout(no_reference_message(settings, timeout_s))
            else:
                f_ref = settings.reference_frequency_hz
            waiting = self._recording_trigger_missing()
            if waiting:
                time.sleep(min(timeout_s, SIM_TIMEOUT_WAIT_S))
                raise LockInTimeout(
                    f"No lock-in data within {timeout_s:g} s: no recording start trigger on "
                    f"{waiting}? (RecordingStart waits for its first rising edge.)")
            frames = settings.burst_frames
            t = np.arange(frames) * frame_periods(settings) / f_ref
            base = HALF_SCALE + self._fixed_pattern
            i = np.empty((frames, *self.shape), dtype=np.float32)
            q = np.empty_like(i)
            i[:] = base
            q[:] = base
            modulation = self._modulation_amplitude()
            if modulation:
                amplitude = (55.0 * settings.sensitivity / 0.05
                             * modulation / 10.0 * settings.n_periods / 10.0)
                led_hz = float(self.led_nodes["SignalGeneratorFrequency"])
                phase = 2 * np.pi * (f_ref - led_hz) * t
                i += (amplitude * np.cos(phase))[:, None, None]
                q += (amplitude * np.sin(phase))[:, None, None]
            chop_phase = self._mw_chop_phase()
            if chop_phase is not None:
                depth = self.nv_depth_counts(float(self.microwave.get_frequency()), settings)
                angle = np.radians(SIM_NV_PHASE_DEG + chop_phase)
                image = (-depth * self._nv_spot).astype(np.float32)
                i += (image * np.float32(np.cos(angle)))[None]
                q += (image * np.float32(np.sin(angle)))[None]
            fm = self._fm_frequencies()
            if fm is not None:
                depth = (self.nv_depth_counts(fm[0], settings)
                         - self.nv_depth_counts(fm[1], settings))
                angle = np.radians(SIM_NV_PHASE_DEG)
                image = (-depth * self._nv_spot).astype(np.float32)
                i += (image * np.float32(np.cos(angle)))[None]
                q += (image * np.float32(np.sin(angle)))[None]
            if self.noise_counts:
                i += self._rng.normal(0.0, self.noise_counts, i.shape).astype(np.float32)
                q += self._rng.normal(0.0, self.noise_counts, q.shape).astype(np.float32)
            i = np.clip(np.rint(i), 0, FULL_SCALE).astype(np.uint16)
            q = np.clip(np.rint(q), 0, FULL_SCALE).astype(np.uint16)
            i[(slice(None), *self.dead_pixels)] = 0
            q[(slice(None), *self.dead_pixels)] = 0
            parts, part_info = self.buffer_parts(i, q)
            i, q, layout, raw_max = assemble_iq(parts, frames, *self.shape,
                                                part_info=part_info)
            self.bursts += 1
            return LockInBurst(i=i, q=q, acquire_s=time.perf_counter() - started,
                               settings=settings.to_dict(), read_back=dict(self.read_back),
                               raw_max=raw_max, part_layout=layout)

    @staticmethod
    def buffer_parts(i, q):
        """What the real camera sends for 10-bit I and Q [frame, y, x]: one
        Mono16 part per channel and frame (raw = 4 x value), all I frames
        then all Q frames, and each part's chunk metadata."""
        frames = len(i)
        parts = [(frame.astype(np.uint16) * 4) for frame in i]
        parts += [(frame.astype(np.uint16) * 4) for frame in q]
        return parts, planar_part_info(frames)

    def close(self):
        with self._lock:
            if self.closed:
                return
            self.led = LedSettings(enabled=False)
            self._led_generator_off()
            self._connected = False
            self.closed = True
            LOGGER.debug("Closed (simulated)")
