import logging
import numpy as np
import threading
import time
from contextlib import contextmanager

from hardware.camera.streaming import StreamController
from utils.camera_diagnostics import log_camera_snap, log_event



LOGGER = logging.getLogger(__name__)

class SimCamera:

    # Same attributes as AndorNeoAndor3, for frames saved from the live
    # view (framework/frame_saving.py); the simulator has no readout settings.
    frame_file_label = "sim_camera"
    readout_settings = None

    def __init__(
        self,
        image_shape=(64, 64),
        microwave=None,
        pulse_streamer=None,
        stream_shutdown_timeout_s=12.0,
    ):

        # =====================================================
        # CONFIGURATION
        # =====================================================

        self.exposure_time = 0.02  # matches AndorNeoAndor3's connect-time default

        self.roi = None

        self.binning = 1

        # =====================================================
        # HARDWARE REFERENCES
        # =====================================================

        self.microwave = microwave

        # Optional: lets odmr_contrast() read whether MW is gated on in
        # the currently loaded pulse sequence, instead of inferring it
        # from the microwave source's power (see odmr_contrast()). None
        # by default -- HardwareManager wires this in sim mode only.
        self.pulse_streamer = pulse_streamer

        # =====================================================
        # INTERNAL STATE
        # =====================================================

        self.image_shape = image_shape

        self.latest_frame = None

        self._lock = threading.Lock()
        self._stream_controller = StreamController()
        self.stream_shutdown_timeout_s = stream_shutdown_timeout_s

        # Interface parity with AndorNeoAndor3's temporary timing
        # diagnostics (see that class). There are no real SDK stages to
        # split here, so this is a single lumped entry per frame -- enough
        # to exercise the ODMR-side instrumentation in sim without crashing.
        self._timing_enabled = False
        self._timing_log = []

        # Interface parity with AndorNeoAndor3's held-open external and
        # software acquisition trios (see that class for the real
        # semantics). There's no real SDK arm/disarm cost to simulate, but
        # the same state machine and defensive self-heal calls are
        # mirrored here so ODMR's and Zero Field's held-open call paths --
        # and the exception/stop-safety/coexistence tests -- exercise
        # identical logic against sim as against real hardware.
        self._acquisition_open = False
        self._acquisition_mode = None
        self._acquisition_frames_served = 0
        self._acquisition_start_count = 0
        self._acquisition_stop_count = 0

        # =====================================================
        # ODMR PHYSICS PARAMETERS
        # =====================================================

        self.base_signal = 1.0

        self.resonance_freq = 2.87e9

        self.linewidth = 5e6

        self.contrast = 0.03

    @property
    def streaming(self):
        return self._stream_controller.is_streaming

    # =========================================================
    # TIMING DIAGNOSTICS (parity stub; see AndorNeoAndor3)
    # =========================================================

    def enable_timing_diagnostics(self, enabled):
        self._timing_enabled = bool(enabled)
        self._timing_log = []

    def pop_timing_log(self):
        log = self._timing_log
        self._timing_log = []
        return log

    def reset_acquisition_counts(self):
        self._acquisition_start_count = 0
        self._acquisition_stop_count = 0

    def get_acquisition_counts(self):
        return (self._acquisition_start_count, self._acquisition_stop_count)

    # =========================================================
    # HELD-OPEN EXTERNAL ACQUISITION (parity stub; see AndorNeoAndor3)
    # =========================================================

    def begin_external_acquisition(self):
        if self._acquisition_open:
            if self._acquisition_mode == "external":
                return
            self._end_held_open_acquisition()
        self._acquisition_open = True
        self._acquisition_mode = "external"
        self._acquisition_frames_served = 0
        self._acquisition_start_count += 1
        if self._timing_enabled:
            self._timing_log.append(("acquisition_start", None, 0.0))

    def grab_external_frame(self, timeout_ms=10000):
        if not (self._acquisition_open and self._acquisition_mode == "external"):
            raise RuntimeError(
                "grab_external_frame() called without an open external "
                "acquisition; call begin_external_acquisition() first."
            )

        # Timed unconditionally, mirroring AndorNeoAndor3.grab_external_frame
        # -- see that method for the derivation of the 0.5x floor. Always
        # >= exposure_time here since _acquire_and_store_frame() genuinely
        # sleeps for it; this exists so a subclass simulating a stale/
        # pre-filled buffer (an implausibly fast return) exercises the
        # same rejection path sim-side that the real driver has.
        wait_t0 = time.perf_counter()
        frame = self._acquire_and_store_frame()
        wait_duration_s = time.perf_counter() - wait_t0

        if self._timing_enabled:
            self._timing_log.append(
                ("wait_buffer", self._acquisition_frames_served, wait_duration_s)
            )

        min_plausible_s = 0.5 * self.exposure_time
        if wait_duration_s < min_plausible_s:
            raise RuntimeError(
                f"grab_external_frame() returned in "
                f"{wait_duration_s * 1000:.3f} ms, faster than the "
                f"{min_plausible_s * 1000:.3f} ms floor implied by the "
                f"{self.exposure_time * 1000:.3f} ms configured exposure. "
                "This buffer was very likely already filled before this "
                "call started waiting -- i.e. a stray camera gate, not the "
                "one belonging to this frame -- and has been rejected "
                "rather than returned as if it were fresh."
            )

        self._acquisition_frames_served += 1
        return frame

    def end_external_acquisition(self):
        self._end_held_open_acquisition()

    def _end_held_open_acquisition(self):
        """Shared teardown for both held-open modes -- mirrors
        AndorNeoAndor3._end_held_open_acquisition(). Mode-agnostic, so
        every defensive self-heal call site below can call this directly
        regardless of which mode (if any) is actually open."""
        if not self._acquisition_open:
            return
        self._acquisition_open = False
        self._acquisition_mode = None
        self._acquisition_stop_count += 1
        if self._timing_enabled:
            self._timing_log.append(("acquisition_stop", None, 0.0))

    @contextmanager
    def external_acquisition(self):
        self.begin_external_acquisition()
        try:
            yield
        finally:
            self.end_external_acquisition()

    # =========================================================
    # HELD-OPEN SOFTWARE ACQUISITION (parity stub; see AndorNeoAndor3)
    # =========================================================

    def begin_software_acquisition(self):
        if self._acquisition_open:
            if self._acquisition_mode == "software":
                return
            self._end_held_open_acquisition()
        self._acquisition_open = True
        self._acquisition_mode = "software"
        self._acquisition_frames_served = 0
        self._acquisition_start_count += 1
        if self._timing_enabled:
            self._timing_log.append(("acquisition_start", None, 0.0))

    def grab_software_frame(self, timeout_ms=10000):
        if not (self._acquisition_open and self._acquisition_mode == "software"):
            raise RuntimeError(
                "grab_software_frame() called without an open software "
                "acquisition; call begin_software_acquisition() first."
            )

        if self._timing_enabled:
            self._timing_log.append(
                ("software_trigger", self._acquisition_frames_served, 0.0)
            )

        # See AndorNeoAndor3.grab_software_frame() for the derivation of
        # this floor -- mirrored here so a subclass simulating an
        # implausibly fast return exercises the same rejection path.
        wait_t0 = time.perf_counter()
        frame = self._acquire_and_store_frame()
        wait_duration_s = time.perf_counter() - wait_t0

        if self._timing_enabled:
            self._timing_log.append(
                ("wait_buffer", self._acquisition_frames_served, wait_duration_s)
            )

        min_plausible_s = 0.5 * self.exposure_time
        if wait_duration_s < min_plausible_s:
            raise RuntimeError(
                f"grab_software_frame() returned in "
                f"{wait_duration_s * 1000:.3f} ms, faster than the "
                f"{min_plausible_s * 1000:.3f} ms floor implied by the "
                f"{self.exposure_time * 1000:.3f} ms configured exposure. "
                "This buffer was very likely already filled with stale "
                "data before this call started waiting, and has been "
                "rejected rather than returned as if it were fresh."
            )

        self._acquisition_frames_served += 1
        return frame

    def end_software_acquisition(self):
        self._end_held_open_acquisition()

    @contextmanager
    def software_acquisition(self):
        self.begin_software_acquisition()
        try:
            yield
        finally:
            self.end_software_acquisition()

    # =========================================================
    # CONNECTION
    # =========================================================

    def connect(self):

        self.configure_camera()

        LOGGER.debug("Connected (simulated).")

    def configure_camera(self):
        """No SDK-level configuration needed for a synthetic camera."""
        pass

    def close(self):
        """Same steps as AndorNeoAndor3.close(): end any acquisition, stop
        the stream; failures logged."""
        if self._acquisition_open:
            self._end_held_open_acquisition()
        try:
            self.stop_stream()
        except Exception:
            LOGGER.exception("SimCamera close: stop_stream() failed")
        self.closed = True

    # =========================================================
    # CONFIGURATION
    # =========================================================

    def set_exposure(self, exposure_s):

        if self._acquisition_open:
            self._end_held_open_acquisition()

        self.exposure_time = exposure_s

    def get_exposure_limits(self):
        """No real hardware floor to query -- a generous fixed range,
        matching AndorNeoAndor3.get_exposure_limits()'s (min_s, max_s)
        shape so GUI code can call either camera uniformly."""
        return (1e-6, 10.0)

    def set_roi(self, roi):

        if self._acquisition_open:
            self._end_held_open_acquisition()

        if roi is None:
            self.roi = None
            return

        # Match the physical sensor ROI alignment used by the Andor driver.
        x0, y0, x1, y1 = roi
        sensor_height, sensor_width = self.image_shape[:2]
        b = self.binning
        width = min(max(1, round((x1 - x0) / b)), sensor_width // b)
        height = min(max(1, round((y1 - y0) / b)), sensor_height // b)
        max_x0 = max(0, sensor_width - width * b)
        max_y0 = max(0, sensor_height - height * b)
        effective_x0 = min(max(0, round(x0 / b)), max_x0 // b)
        effective_y0 = min(max(0, round(y0 / b)), max_y0 // b)
        self.roi = (
            effective_x0 * b,
            effective_y0 * b,
            effective_x0 * b + width * b,
            effective_y0 * b + height * b,
        )

    def set_binning(self, binning):

        if self._acquisition_open:
            self._end_held_open_acquisition()

        self.binning = binning

    # =========================================================
    # ODMR MODEL
    # =========================================================

    def odmr_contrast(self):

        if self.microwave is None:
            return 0

        if not self._mw_asserted():
            return 0

        f = self.microwave.frequency

        # Lorentzian dip
        gamma = self.linewidth

        lorentz = (
            1 /
            (
                1 +
                ((f - self.resonance_freq) / gamma) ** 2
            )
        )

        return self.contrast * lorentz

    def _mw_asserted(self):
        """Whether MW is gated on for the frame about to be generated.

        When wired to a pulse_streamer, reads whether the currently
        loaded sequence asserts the MW channel -- this is the real
        gating mechanism now that MW on/off comes from the channel-2
        switch rather than the source's own power (see
        ODMRExperiment.acquire_frame()/build_sequence()). Anchored to
        whatever load_sequence() last set (a plain attribute,
        SimPulseStreamer.sequence), which is written synchronously
        before the threaded fire()/run() call in
        acquire_triggered_frame() even starts -- so this is always
        current by the time a frame is generated, no race with run()'s
        own (deliberately slow, for-visibility) simulated playback.

        Falls back to the source's own power when no pulse_streamer is
        wired (e.g. test fixtures that construct SimCamera(microwave=...)
        alone) -- preserves the previous behavior unchanged for them:
        ODMRExperiment used to signal "off" with a deeply attenuated
        power (-100 dBm) and "on" with the configured power (typically
        -10..0 dBm); -50 dBm sits well below any realistic "on" power and
        well above the -100 dBm off convention.
        """
        if self.pulse_streamer is not None:
            sequence = getattr(self.pulse_streamer, "sequence", None)
            if sequence is None:
                return False
            mw_channel = self.pulse_streamer.channel_map.get("MW")
            return any(
                p.channel == mw_channel and p.state
                for p in sequence.digital_pulses
            )

        power = getattr(self.microwave, "power", None)
        return power is not None and power > -50

    # =========================================================
    # FRAME GENERATION
    # =========================================================

    def _generate_frame(self):

        # ODMR dip
        dip = self.odmr_contrast()

        signal = self.base_signal * (1 - dip)

        noise = np.random.normal(
            0,
            0.01,
            self.image_shape
        )

        frame = signal + noise
        return self._apply_acquisition_state(frame)

    def _apply_acquisition_state(self, frame):
        """Mirror hardware AOI/binning so simulation follows live settings."""
        if self.roi is not None:
            x0, y0, x1, y1 = self.roi
            frame = frame[y0:y1, x0:x1]

        if self.binning > 1:
            height, width = frame.shape
            height -= height % self.binning
            width -= width % self.binning
            frame = frame[:height, :width]
            frame = frame.reshape(
                height // self.binning,
                self.binning,
                width // self.binning,
                self.binning,
            ).sum(axis=(1, 3))
        return frame

    # =========================================================
    # SNAP
    # =========================================================

    def snap(self):

        if self._acquisition_open:
            self._end_held_open_acquisition()

        log_camera_snap(type(self).__name__)

        # Mirrors AndorNeoAndor3.snap()'s eight sub-stages for log-shape
        # parity (see that method). There's no real SDK cost to attribute
        # to most of them here -- only the exposure sleep inside
        # _acquire_and_store_frame() is genuinely non-zero, folded into
        # "wait_buffer" to match where the real driver's own dominant cost
        # lands.
        timing = self._timing_enabled

        if timing:
            self._timing_log.append(("trigger_mode_set", None, 0.0))
            self._timing_log.append(("queue_buffer", None, 0.0))
            self._timing_log.append(("acquisition_start", None, 0.0))
            self._timing_log.append(("software_trigger", None, 0.0))

        t0 = time.perf_counter() if timing else None
        frame = self._acquire_and_store_frame()
        if timing:
            self._timing_log.append(("wait_buffer", None, time.perf_counter() - t0))
            self._timing_log.append(("buffer_to_image", None, 0.0))
            self._timing_log.append(("acquisition_stop", None, 0.0))
            self._timing_log.append(("flush", None, 0.0))

        return frame

    def _acquire_and_store_frame(self):
        """Shared by snap() and grab_external_frame(). Kept separate from
        snap() so grab_external_frame() (called while _acquisition_open is
        True, by design) doesn't trip snap()'s own defensive self-heal."""

        time.sleep(self.exposure_time)

        frame = self._generate_frame()

        with self._lock:

            self.latest_frame = frame

        return frame

    # =========================================================
    # EXTERNAL TRIGGER SNAP
    # =========================================================

    def snap_external_trigger(self, timeout_ms=10000):
        """External triggering is a hardware-timing concept that doesn't
        apply to a synthetic frame source; behaves like snap().

        Routed through snap_external_frames() (rather than calling snap()
        directly) so it exercises the same call path as the real driver's
        snap_external_trigger() -> snap_external_frames().
        """
        return self.snap_external_frames(nframes=1, timeout_ms=timeout_ms)[0]

    def snap_external_frames(self, nframes, timeout_ms=10000):
        """Arm, grab nframes, disarm -- mirrors AndorNeoAndor3's
        composition on top of begin_/grab_/end_external_acquisition."""

        frames = []
        with self.external_acquisition():
            for _ in range(nframes):
                frames.append(self.grab_external_frame(timeout_ms))
        return frames

    # =========================================================
    # STREAMING
    # =========================================================

    def start_stream(self):
        if self._acquisition_open:
            self._end_held_open_acquisition()
        log_event("start_stream", source="live stream", camera_type=type(self).__name__)
        self._stream_controller.start(self._stream_loop)

    def _stream_loop(self):
        log_event("stream_thread_start", source="live stream", camera_type=type(self).__name__)
        try:
            while not self._stream_controller.wait(0):
                def acquire():
                    log_event("camera.acquisition", source="live stream", camera_type=type(self).__name__, caller_function="_stream_loop", caller_file=__file__)
                    frame = self._generate_frame()
                    with self._lock:
                        self.latest_frame = frame

                if not self._stream_controller.acquire_once(acquire):
                    break

                self._stream_controller.wait(self.exposure_time)
        finally:
            log_event("stream_thread_exit", source="live stream", camera_type=type(self).__name__)

    def stop_stream(self, timeout_s=None):
        log_event("stop_stream", source="live stream", camera_type=type(self).__name__)
        timeout_s = (
            self.stream_shutdown_timeout_s
            if timeout_s is None
            else timeout_s
        )
        self._stream_controller.stop(timeout_s)

    # =========================================================
    # GET FRAME
    # =========================================================

    def get_latest_frame(self):

        with self._lock:

            if self.latest_frame is None:
                return None

            return self.latest_frame.copy()
