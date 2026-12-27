import numpy as np
import time
import threading
import logging
import os

from framework.scan_experiment import ScanExperiment
from framework.camera_ownership import exclusive_camera_access
from framework.fluorescence import mean_fluorescence
from framework.roi import validate_roi
from framework.field_direction import unit_direction, vector_along
from sequencing.pulse_sequence import PulseSequence


LOGGER = logging.getLogger(__name__)


# =====================================================
# MAGNETIC FIELD DURING AN ODMR SCAN
# =====================================================
# config["magnet_field_mode"]. A config without the key (direct callers,
# older scripts and tests) means FIELD_MODE_LEAVE: no magnet command at all,
# exactly as before this setting existed. The GUI's default is
# FIELD_MODE_ZERO, because zero-field ESR must be taken at calibrated zero,
# not with the coils off (see CLAUDE.md).
FIELD_MODE_ZERO = "field_zero"
FIELD_MODE_CUSTOM = "custom_vector"
FIELD_MODE_LEAVE = "leave_as_is"
FIELD_MODES = (FIELD_MODE_ZERO, FIELD_MODE_CUSTOM, FIELD_MODE_LEAVE)

# config["magnet_vector_entry"]: how a FIELD_MODE_CUSTOM vector is given.
# Components: magnet_custom_vector_gauss [x, y, z]. Direction: the signed
# magnet_field_magnitude_gauss along magnet_field_direction (normalised),
# turned into [x, y, z] once by framework.field_direction.vector_along() and
# then commanded exactly like components. A config without the key means
# components, as before this setting existed.
VECTOR_ENTRY_COMPONENTS = "components"
VECTOR_ENTRY_DIRECTION = "direction"
VECTOR_ENTRIES = (VECTOR_ENTRY_COMPONENTS, VECTOR_ENTRY_DIRECTION)

COILS_OFF_NOTE = "coils off: diamond sees the lab background field"
NO_MAGNET_NOTE = "no magnet available: field neither controlled nor recorded"

_AXES = ("x", "y", "z")

MAGNET_FIELD_DEFINITIONS = {
    "magnet_field_mode": (
        "field_zero: magnet enabled and calibrated zero (0, 0, 0) G commanded "
        "for the whole scan; custom_vector: magnet enabled and "
        "magnet_commanded_vector_gauss commanded for the whole scan; "
        "leave_as_is: ODMR sent no magnet command."
    ),
    "magnet_vector_entry": (
        "custom_vector only: 'components' (X, Y, Z entered) or 'direction' "
        "(a magnitude along a direction entered); null in other modes. Either "
        "way magnet_commanded_vector_gauss is what was commanded."
    ),
    "magnet_field_direction": (
        "direction entry only: unit vector [nx, ny, nz] the field points "
        "along (coil X, Y, Z axes); null otherwise."
    ),
    "magnet_field_magnitude_gauss": (
        "direction entry only: signed field magnitude along "
        "magnet_field_direction, in G (negative = opposite direction); "
        "null otherwise. magnet_commanded_vector_gauss = magnitude * direction."
    ),
    "magnet_field_description": (
        "direction entry only (key absent otherwise): the same in words, "
        "e.g. '4 G along [0.707, 0.707, 0]'."
    ),
    "magnet_enabled": "Whether the coil supplies were enabled during the scan.",
    "magnet_commanded_vector_gauss": (
        "[x, y, z] total field ODMR commanded at scan setup, in G (null in "
        "leave_as_is). Calibrated: 0 G means the lab background is cancelled."
    ),
    "magnet_model_vector_gauss": (
        "[x, y, z] field of the magnet's calibration model at scan setup, in "
        "G. A model value, not a measurement: there is no field readback."
    ),
    "magnet_model_polarity": "Relay branch per axis [x, y, z]: '+', '-', '?' (unknown).",
    "magnet_calibration_background_gauss": (
        "Only with the coils off: [x, y, z] zero-current intercept of each "
        "axis's retained calibration branch, in G. A calibration estimate of "
        "the lab background field at the diamond, not a measurement."
    ),
}


class MagnetFieldRangeError(ValueError):
    """The requested ODMR field can't be reached by the magnet."""


def magnet_field_problem(magnet, vector_gauss):
    """(axis_name, message) if *vector_gauss* can't be reached, else None.

    Runs each axis's plan_field() -- pure calculation, no I/O -- as the Zero
    Field pre-scan check does. Only ValueError (out of range / non-finite)
    counts. RuntimeError is a relay-state precondition, notably the
    unsynchronized relays before the magnet's first enable(), which the
    scan's own enable() resolves; set_vector() re-validates afterwards.
    """
    for name, value_gauss in zip(_AXES, vector_gauss):
        try:
            getattr(magnet, name).plan_field(value_gauss * 0.1 + 0.0)
        except ValueError as error:
            return name, str(error)
        except RuntimeError:
            continue
    return None


def vector_entry(config):
    """The custom-vector entry from *config* (components when absent)."""
    entry = config.get("magnet_vector_entry", VECTOR_ENTRY_COMPONENTS)
    if entry not in VECTOR_ENTRIES:
        raise ValueError(f"Unknown magnet_vector_entry {entry!r}")
    return entry


def direction_entry(config):
    """(unit direction, magnitude G) of a direction entry.

    Raises ValueError for a zero/invalid direction or a non-finite
    magnitude; nothing is commanded in that case.
    """
    direction = unit_direction(config.get("magnet_field_direction"))
    magnitude = config.get("magnet_field_magnitude_gauss")
    vector_along(magnitude, direction)  # validates the magnitude
    return direction, float(magnitude)


def commanded_vector_gauss(config, mode):
    """(x, y, z) G a scan in *mode* commands with *config*; None for leave.

    Both custom-vector entries end here as three components, so a direction
    entry is commanded exactly like the same X, Y, Z typed in directly.
    """
    if mode == FIELD_MODE_ZERO:
        return (0.0, 0.0, 0.0)
    if mode == FIELD_MODE_CUSTOM:
        if vector_entry(config) == VECTOR_ENTRY_DIRECTION:
            direction, magnitude = direction_entry(config)
            return tuple(vector_along(magnitude, direction))
        vector = config.get("magnet_custom_vector_gauss", (0.0, 0.0, 0.0))
        if len(vector) != 3:
            raise ValueError("magnet_custom_vector_gauss needs three values")
        return tuple(float(v) for v in vector)
    return None


def format_direction(direction):
    """'[0.707, 0.707, 0]' for a unit direction."""
    return "[" + ", ".join(f"{round(n, 3) + 0.0:g}" for n in direction) + "]"


def _polarity_symbol(polarity):
    """'+'/'-' for a synchronized relay branch, '?' when unknown."""
    return {1: "+", -1: "-"}.get(getattr(polarity, "value", None), "?")


def _gauss(value_mT):
    return None if value_mT is None else float(value_mT) * 10.0


class InvalidPixelNeighborhoodError(RuntimeError):
    """An invalid OFF pixel has no valid pixel in its immediate neighborhood."""

    def __init__(self, y, x, invalid_count):
        super().__init__(
            f"Invalid OFF pixel at (y={y}, x={x}) has no valid neighbor "
            f"within its 3x3 neighborhood ({invalid_count} invalid pixels)."
        )
        self.invalid_count = invalid_count


def normalize_odmr_pair_per_pixel(frame_off, frame_on, baseline=0.0):
    """Normalize an OFF/ON pair and locally repair only invalid OFF pixels.

    Replacement values use valid normalized pixels from the original image,
    so adjacent invalid pixels never contribute to one another's repair.
    Returns ``(normalized_image, invalid_count, repaired_count)``.
    """
    frame_off = np.asarray(frame_off, dtype=np.float64)
    frame_on = np.asarray(frame_on, dtype=np.float64)
    if frame_off.ndim != 2 or frame_on.ndim != 2:
        raise ValueError("ODMR pixel normalization expects 2-D OFF/ON images.")
    if frame_off.shape != frame_on.shape:
        raise ValueError("ODMR OFF/ON frame dimensions differ.")

    valid = frame_off > baseline
    invalid_yx = np.argwhere(~valid)
    invalid_count = int(len(invalid_yx))
    normalized = np.empty(frame_off.shape, dtype=np.float64)
    normalized[valid] = 100.0 * (frame_on[valid] - baseline) / (frame_off[valid] - baseline)
    if invalid_count == 0:
        return normalized, 0, 0

    height, width = frame_off.shape
    repairs = []
    for y, x in invalid_yx:
        y0, y1 = max(0, y - 1), min(height, y + 2)
        x0, x1 = max(0, x - 1), min(width, x + 2)
        neighborhood_valid = valid[y0:y1, x0:x1].copy()
        neighborhood_valid[y - y0, x - x0] = False
        if not np.any(neighborhood_valid):
            raise InvalidPixelNeighborhoodError(int(y), int(x), invalid_count)
        neighbor_values = normalized[y0:y1, x0:x1][neighborhood_valid]
        repairs.append((int(y), int(x), float(np.mean(neighbor_values))))

    for y, x, value in repairs:
        normalized[y, x] = value
    return normalized, invalid_count, len(repairs)


class ODMRExperiment(ScanExperiment):

    scan_axis_name = "frequency"
    scan_axis_unit = "Hz"

    # ODMR sets the field at most once, at scan setup (setup_magnet_field()),
    # and it then stays fixed for the whole scan. Read by MainWindow when
    # announcing a run, so MagnetControlWindow can warn accordingly (see
    # CLAUDE.md).
    MAGNET_IS_SWEPT = False

    def __init__(self, hardware, config, acquisition_roi=None):

        super().__init__(hardware, config)
        self.acquisition_roi = validate_roi(acquisition_roi)

        if all(key in config for key in ("f_start", "f_stop", "steps")):
            self.scan_vector = np.linspace(
                config["f_start"],
                config["f_stop"],
                config["steps"],
            )

        # =====================================================
        # TIMING DIAGNOSTICS (off by default; temporary instrumentation)
        # =====================================================
        # Enabled via config["timing_diagnostics"] or the NV_ODMR_TIMING=1
        # environment variable. Never set by the GUI panel itself.
        self._timing = bool(config.get("timing_diagnostics", False)) or (
            os.environ.get("NV_ODMR_TIMING") == "1"
        )
        self._timing_log = []
        self._timing_epoch = time.perf_counter()

        # Whether a scan-wide held-open camera acquisition is currently
        # active (see begin_camera_acquisition/end_camera_acquisition
        # below). acquire_triggered_frame() checks this to decide whether
        # to pull a frame from the already-armed camera or fall back to
        # the camera's own self-contained per-call snap_external_trigger().
        self._acquisition_open = False

        # Whether the once-per-scan baseline-margin warning (see
        # process_frame) has already fired for the current scan.
        self._baseline_margin_warned = False

        # The camera's genuinely read-back exposure at scan start (see
        # configure_acquisition()), for comparison against config
        # ["exposure_s"] (what camera_gate_s was sized from) and for
        # recording alongside the requested value in saved metadata.
        # None until configure_acquisition() runs.
        self.actual_exposure_s = None

        # What setup_magnet_field() did and saw; merged into saved metadata.
        # None until it runs.
        self.magnet_field_record = None

    # =====================================================
    # SETUP
    # =====================================================

    def setup(self):

        super().setup()

    def reset_baseline_warning_state(self):
        """Call once at scan start so the once-per-scan baseline-margin
        warning (see process_frame) can fire again for a new scan, rather
        than staying silenced from a previous one."""
        self._baseline_margin_warned = False

    # =====================================================
    # MAGNETIC FIELD (set once, before any MW or camera action)
    # =====================================================

    def magnet_field_mode(self):
        """The effective mode: FIELD_MODE_LEAVE without a magnet."""
        mode = self.config.get("magnet_field_mode", FIELD_MODE_LEAVE)
        if mode not in FIELD_MODES:
            raise ValueError(f"Unknown magnet_field_mode {mode!r}")
        if self._magnet() is None:
            return FIELD_MODE_LEAVE
        return mode

    def _magnet(self):
        get = getattr(self.hw, "get", None)
        return get("magnet") if callable(get) else None

    def target_field_gauss(self):
        """(x, y, z) G this scan commands, or None in FIELD_MODE_LEAVE."""
        return commanded_vector_gauss(self.config, self.magnet_field_mode())

    def _vector_entry_record(self, mode):
        """How a custom vector was entered; all null outside custom_vector."""
        record = {
            "magnet_vector_entry": None,
            "magnet_field_direction": None,
            "magnet_field_magnitude_gauss": None,
        }
        if mode != FIELD_MODE_CUSTOM:
            return record
        entry = vector_entry(self.config)
        record["magnet_vector_entry"] = entry
        if entry == VECTOR_ENTRY_DIRECTION:
            direction, magnitude = direction_entry(self.config)
            record["magnet_field_direction"] = direction
            record["magnet_field_magnitude_gauss"] = magnitude
            record["magnet_field_description"] = (
                f"{magnitude:g} G along {format_direction(direction)}"
            )
        return record

    def setup_magnet_field(self):
        """Set the scan's field (if the mode asks for one) and record it.

        Field zero / custom vector: refuse an unreachable vector before any
        magnet command, enable the magnet if it is off, then one
        set_vector(). Nothing changes the field again during the scan.
        Leave as is (and no magnet): no magnet command, state only read.
        Uses only the injected magnet object -- no concrete class import.
        Returns the metadata record, also kept as magnet_field_record.
        """
        magnet = self._magnet()
        mode = self.magnet_field_mode()
        target = self.target_field_gauss()
        record = {
            "magnet_field_mode": mode,
            "magnet_available": magnet is not None,
            "magnet_enabled_by_scan": False,
            "magnet_commanded_vector_gauss": None if target is None else list(target),
            "magnet_relay_flip_axes": None,
            **self._vector_entry_record(mode),
            "magnet_field_definitions": dict(MAGNET_FIELD_DEFINITIONS),
        }
        if target is not None:
            problem = magnet_field_problem(magnet, target)
            if problem is not None:
                axis, message = problem
                raise MagnetFieldRangeError(
                    f"{message} Requested ODMR field: "
                    f"({', '.join(f'{v:g}' for v in target)}) G "
                    f"({axis.upper()} axis out of range)."
                )
            if not magnet.is_enabled():
                magnet.enable()
                record["magnet_enabled_by_scan"] = True
            flipped = magnet.set_vector(
                bx=target[0] * 0.1 + 0.0,
                by=target[1] * 0.1 + 0.0,
                bz=target[2] * 0.1 + 0.0,
            )
            flipped = flipped if isinstance(flipped, (set, frozenset)) else ()
            record["magnet_relay_flip_axes"] = ",".join(sorted(flipped))
        record.update(self._magnet_state_record(magnet))
        self.magnet_field_record = record
        return record

    @staticmethod
    def _magnet_state_record(magnet):
        """Enabled state, model vector/polarity and, with the coils off, the
        calibration background. Reads only; never commands the magnet."""
        if magnet is None:
            return {
                "magnet_enabled": None,
                "magnet_model_vector_gauss": None,
                "magnet_model_polarity": None,
                "magnet_field_note": NO_MAGNET_NOTE,
            }
        enabled = bool(magnet.is_enabled())
        vector = magnet.get_vector()
        get_polarities = getattr(magnet, "get_polarities", None)
        polarities = get_polarities() if callable(get_polarities) else {}
        record = {
            "magnet_enabled": enabled,
            "magnet_model_vector_gauss": [_gauss(vector.get(a)) for a in _AXES],
            "magnet_model_polarity": [_polarity_symbol(polarities.get(a)) for a in _AXES],
        }
        if not enabled:
            # Zero current: each axis sits at its retained branch's
            # intercept (positive before the relays are synchronized).
            record["magnet_calibration_background_gauss"] = [
                _gauss(getattr(magnet, a).current_to_field(0.0)) for a in _AXES
            ]
            record["magnet_field_note"] = COILS_OFF_NOTE
        return record

    def setup_scan(self):
        self.setup_magnet_field()
        self.configure_acquisition()
        self.image_cube.scan_axis_name = self.scan_axis_name
        self.image_cube.scan_axis_unit = self.scan_axis_unit
        self.image_cube.scan_axis_values = self.scan_vector

    # Measured at the rig: requested 10.000 ms -> camera held 9.997 ms
    # (-3 us); requested 20.000 ms -> camera held 20.003 ms (+3 us). The
    # sensor snaps to the nearest whole row period, so this offset is a
    # fixed ~3 us regardless of exposure, not a proportional error. 100 us
    # sits far above that quantisation noise floor while staying far below
    # anything that could matter at the ms-scale exposures this was
    # measured at: a genuine fault (a failed SDK write, or camera_gate_s
    # sized from a stale value) would be off by milliseconds, not
    # microseconds.
    #
    # At sub-millisecond exposures a flat 100us stops being a small
    # fraction of the exposure -- the actual epsilon used is capped at
    # this value but scales down proportionally below ~500us requested
    # exposure (see _drift_epsilon_s()), floored at
    # _EXPOSURE_DRIFT_FLOOR_S so it never drops below the fixed
    # quantisation noise above, at any exposure.
    _EXPOSURE_DRIFT_EPSILON_S = 100e-6
    _EXPOSURE_DRIFT_FLOOR_S = 20e-6

    @classmethod
    def _drift_epsilon_s(cls, requested_exposure_s):
        """Warning threshold for actual-vs-requested exposure drift.

        Capped at _EXPOSURE_DRIFT_EPSILON_S (unchanged at the validated
        ms-scale working point: requested_exposure_s >= 500us puts the cap
        below 20% of the exposure, so it's what applies). Below that, it
        scales down proportionally so the check stays meaningful instead
        of approaching the exposure itself. Floored at
        _EXPOSURE_DRIFT_FLOOR_S, which doesn't scale down, because the
        fixed ~3us quantisation noise it guards against doesn't either.
        """
        return max(
            cls._EXPOSURE_DRIFT_FLOOR_S,
            min(cls._EXPOSURE_DRIFT_EPSILON_S, 0.2 * requested_exposure_s),
        )

    def configure_acquisition(self):
        """Apply this experiment's temporary camera AOI while it is borrowed.

        Also reads back the camera's actual exposure (see AndorNeoAndor3.
        set_exposure()/configure_camera() -- genuine SDK readback, not the
        last-requested value) and compares it against config["exposure_s"],
        which is what camera_gate_s in build_sequence() was sized from.
        Logged, not raised: sCMOS row-period quantisation routinely
        produces a few microseconds of difference (see
        _drift_epsilon_s()) that is not itself a fault.
        """
        camera = self.hw["camera"]
        camera.set_roi(self.acquisition_roi)

        self.actual_exposure_s = getattr(camera, "exposure_time", None)
        requested_exposure_s = self.config.get("exposure_s")
        if (
            self.actual_exposure_s is not None
            and requested_exposure_s is not None
            and abs(self.actual_exposure_s - requested_exposure_s)
            > self._drift_epsilon_s(requested_exposure_s)
        ):
            LOGGER.warning(
                "Camera exposure differs from the requested value: "
                "requested exposure_s=%.6f s, camera actually holds "
                "%.6f s (difference %.6f s). camera_gate_s was sized from "
                "the requested value. A difference this large may "
                "indicate a failed SDK write or stale configuration.",
                requested_exposure_s,
                self.actual_exposure_s,
                self.actual_exposure_s - requested_exposure_s,
            )

    # =====================================================
    # TIMING DIAGNOSTICS
    # =====================================================
    # Off by default (see __init__). When disabled, every call site below
    # is a single cached-bool check -- no perf_counter() call, no list
    # append, no allocation. Temporary instrumentation; not a permanent
    # feature.

    def timing_enabled(self):
        return self._timing

    def reset_timing(self):
        """Start a fresh timing epoch and log. Call once at scan start."""
        self._timing_log = []
        self._timing_epoch = time.perf_counter()

    def pop_timing_log(self):
        """Return and clear accumulated timing records (bounds growth)."""
        log = self._timing_log
        self._timing_log = []
        return log

    def set_camera_timing(self, enabled):
        """Enable/disable the camera driver's own stage-level timing.

        Only ODMR calls camera.snap_external_frames(); live view and Zero
        Field use camera.snap(), which this never touches. Disabling here
        also clears the camera-side log (see AndorNeoAndor3.
        enable_timing_diagnostics), so nothing lingers after a scan ends.
        """
        camera = self.hw["camera"]
        if hasattr(camera, "enable_timing_diagnostics"):
            camera.enable_timing_diagnostics(enabled)

    def pop_camera_timing_log(self):
        camera = self.hw["camera"]
        if hasattr(camera, "pop_timing_log"):
            return camera.pop_timing_log()
        return []

    def _record_timing(self, repeat_index, frame_label, stage, t0):
        if not self._timing:
            return
        self._timing_log.append({
            "repeat_index": repeat_index,
            "frame": frame_label,
            "stage": stage,
            "t_start_rel_s": t0 - self._timing_epoch,
            "duration_s": time.perf_counter() - t0,
        })

    def _merge_camera_log(self, repeat_index, frame_label, start_rel):
        """Pop the camera's own per-stage log and fold it into ours.

        Camera-side entries only carry a duration, not an absolute
        timestamp, so their t_start_rel_s is reconstructed by walking
        forward from start_rel in call order -- correct as long as the
        caller pops right after the call whose stages it wants to
        attribute (both acquire_triggered_frame and begin_/end_
        camera_acquisition below do this immediately).
        """
        if not self._timing:
            return
        running_t = start_rel
        for stage, frame_idx, duration in self.pop_camera_timing_log():
            label = f"camera.{stage}" if frame_idx is None else f"camera.{stage}[{frame_idx}]"
            self._timing_log.append({
                "repeat_index": repeat_index,
                "frame": frame_label,
                "stage": label,
                "t_start_rel_s": running_t,
                "duration_s": duration,
            })
            running_t += duration

    # =====================================================
    # HELD-OPEN CAMERA ACQUISITION (scan-wide arm/disarm)
    # =====================================================

    def begin_camera_acquisition(self):
        """Arm the camera once for the whole scan, if it supports it.

        hasattr-guarded so a camera/test-double lacking the new driver
        API (e.g. an older sim, or a fake used only for set_roi()) simply
        never gets the held-open path -- acquire_triggered_frame() then
        falls back to the camera's own self-contained per-frame method.
        """
        camera = self.hw["camera"]
        if not hasattr(camera, "begin_external_acquisition"):
            return
        t0 = time.perf_counter() if self._timing else None
        camera.begin_external_acquisition()
        self._acquisition_open = True
        if self._timing:
            self._merge_camera_log(None, None, t0 - self._timing_epoch)

    def end_camera_acquisition(self):
        """Disarm the camera. Safe to call even if begin_ was never
        called, or if the camera lacks the new API -- always leaves
        self._acquisition_open False."""
        camera = self.hw["camera"]
        self._acquisition_open = False
        if not hasattr(camera, "end_external_acquisition"):
            return
        t0 = time.perf_counter() if self._timing else None
        camera.end_external_acquisition()
        if self._timing:
            self._merge_camera_log(None, None, t0 - self._timing_epoch)

    def reset_acquisition_counts(self):
        camera = self.hw["camera"]
        if hasattr(camera, "reset_acquisition_counts"):
            camera.reset_acquisition_counts()

    def get_acquisition_counts(self):
        camera = self.hw["camera"]
        if hasattr(camera, "get_acquisition_counts"):
            return camera.get_acquisition_counts()
        return (None, None)

    def run(self):
        """Run a scan under one exclusive camera lease."""
        with exclusive_camera_access(self.hw["camera"]):
            return super().run()

    # =====================================================
    # CLEANUP
    # =====================================================

    def cleanup(self):

        try:
            self.switch_rf_off()
        finally:
            super().cleanup()

    def switch_rf_off(self):
        """RF output off: the SG386 is on only during an ODMR scan.

        Called when a scan ends, on every exit path (ODMRWorker._finish(),
        and cleanup() for a direct run()). A failure is logged, not raised,
        so the rest of the scan's cleanup still runs. Returns True if the
        command was sent without error (or there is no microwave source)."""
        mw = self.hw.get("microwave") if hasattr(self.hw, "get") else None
        if mw is None or not hasattr(mw, "rf_off"):
            return True
        try:
            mw.rf_off()
        except Exception:
            LOGGER.exception("Could not switch the SG386 RF output off after the ODMR scan")
            return False
        return True

    # =====================================================
    # BUILD PULSE SEQUENCE
    # =====================================================

    def build_sequence(self, mw_on=True):

        seq = PulseSequence()

        channels = self.hw["channels"]

        laser_ch = channels["greenLaser"]
        mw_ch = channels["MW"]
        det_ch = channels["detector"]

        exposure_s = self.config.get("exposure_s", 0.02)
        exposure_ns = int(exposure_s * 1e9)

        trigger_delay_s = self.config.get("trigger_delay_s", 0.05)
        trigger_delay_ns = int(trigger_delay_s * 1e9)

        camera_gate_s = self.config.get("camera_gate_s", exposure_s)
        camera_gate_ns = int(camera_gate_s * 1e9)

        pulse_lead_s = self.config.get("pulse_lead_s", 0.002)   # 2 ms before camera
        pulse_tail_s = self.config.get("pulse_tail_s", 0.002)   # 2 ms after camera

        pulse_lead_ns = int(pulse_lead_s * 1e9)
        pulse_tail_ns = int(pulse_tail_s * 1e9)

        camera_t = trigger_delay_ns + pulse_lead_ns
        pulse_t = camera_t - pulse_lead_ns
        pulse_duration_ns = camera_gate_ns + pulse_lead_ns + pulse_tail_ns

        # Laser ON slightly before camera and after camera
        seq.add_pulse(
            channel=laser_ch,
            start_ns=pulse_t,
            duration_ns=pulse_duration_ns
        )

        # MW switch ON only for MW ON measurement
        if mw_on:
            seq.add_pulse(
                channel=mw_ch,
                start_ns=pulse_t,
                duration_ns=pulse_duration_ns
            )

        # Camera trigger
        seq.add_pulse(
            channel=det_ch,
            start_ns=camera_t,
            duration_ns=camera_gate_ns
        )

        return seq
    # ==================

    def build_repeated_off_on_sequence(self, repeats):

        seq = PulseSequence()

        channels = self.hw["channels"]

        laser_ch = channels["greenLaser"]
        mw_ch = channels["MW"]
        det_ch = channels["detector"]

        exposure_s = self.config.get("exposure_s", 0.02)
        exposure_ns = int(exposure_s * 1e9)

        trigger_delay_s = self.config.get("trigger_delay_s", 0.05)
        trigger_delay_ns = int(trigger_delay_s * 1e9)

        camera_gate_s = self.config.get("camera_gate_s", exposure_s)
        camera_gate_ns = int(camera_gate_s * 1e9)

        # frame_gap_s doesn't exist in the real acquisition path -- each
        # frame there is fired by its own acquire_triggered_frame() call,
        # separated by reset_delay_s + fire_delay_s (the real dead time
        # between one frame's gate and the next one's dispatch beginning).
        # Reused here purely as this preview's inter-frame spacing so
        # frames render visibly apart; this is still a fabricated combined
        # sequence the hardware never actually runs (see acquire_frame(),
        # which fires two independent single-shot sequences instead).
        frame_gap_s = (
            self.config.get("reset_delay_s", 0.010)
            + self.config.get("fire_delay_s", 0.010)
        )
        frame_gap_ns = int(frame_gap_s * 1e9)

        pulse_lead_s = self.config.get("pulse_lead_s", 0.002)
        pulse_tail_s = self.config.get("pulse_tail_s", 0.002)

        pulse_lead_ns = int(pulse_lead_s * 1e9)
        pulse_tail_ns = int(pulse_tail_s * 1e9)

        camera_t = trigger_delay_ns + pulse_lead_ns
        pulse_duration_ns = camera_gate_ns + pulse_lead_ns + pulse_tail_ns

        for _ in range(repeats):

            # ==========================
            # MW OFF frame
            # ==========================

            pulse_t = camera_t - pulse_lead_ns

            seq.add_pulse(
                channel=laser_ch,
                start_ns=pulse_t,
                duration_ns=pulse_duration_ns
            )

            seq.add_pulse(
                channel=det_ch,
                start_ns=camera_t,
                duration_ns=camera_gate_ns
            )

            camera_t += camera_gate_ns + frame_gap_ns

            # ==========================
            # MW ON frame
            # ==========================

            pulse_t = camera_t - pulse_lead_ns

            seq.add_pulse(
                channel=laser_ch,
                start_ns=pulse_t,
                duration_ns=pulse_duration_ns
            )

            seq.add_pulse(
                channel=mw_ch,
                start_ns=pulse_t,
                duration_ns=pulse_duration_ns
            )

            seq.add_pulse(
                channel=det_ch,
                start_ns=camera_t,
                duration_ns=camera_gate_ns
            )

            camera_t += camera_gate_ns + frame_gap_ns

        return seq
    
    # ==================
    def acquire_triggered_frames(self, pulse, seq, nframes):

        camera = self.hw["camera"]

        pulse.load_sequence(seq)

        pulse.reset_outputs()
        #time.sleep(0.005)
        reset_delay_s = self.config.get("reset_delay_s", 0.010)
        time.sleep(reset_delay_s)

        def fire():
            #time.sleep(0.005)
            fire_delay_s = self.config.get("fire_delay_s", 0.010)
            time.sleep(fire_delay_s)
            pulse.run()

        trigger_thread = threading.Thread(target=fire, daemon=True)
        trigger_thread.start()

        t0 = time.time()

        frames = camera.snap_external_frames(
            nframes=nframes,
            timeout_ms=10000
        )

        t1 = time.time()

        trigger_thread.join()

        LOGGER.debug(
            "Multi-frame acquisition: %d frames in %.3fs", nframes, t1 - t0
        )

        return frames
    # =====================================================
    # FRAME PROCESSING
    # =====================================================

    def _mean_fluorescence(self, frame):
        """Return mean fluorescence per pixel from the received frame."""
        return mean_fluorescence(frame)

    def _integrate_frame(self, frame):
        """Backward-compatible alias for the former frame integration hook."""
        return self._mean_fluorescence(frame)

    def process_frame(self, frame):
        """Process a raw camera frame or one ODMR OFF/ON acquisition."""
        frame = np.asarray(frame)

        # A single camera image remains supported for callers that used this
        # method directly before ODMR became a ScanExperiment.
        if frame.ndim == 2:
            return self._mean_fluorescence(frame)

        pairs = frame[np.newaxis, ...] if frame.ndim == 3 else frame
        i_off_list = []
        i_on_list = []
        signals = []

        baseline = self.config.get("baseline_counts", 0.0)

        for r, pair in enumerate(pairs):
            I_off = self._mean_fluorescence(pair[0])
            I_on = self._mean_fluorescence(pair[1])

            LOGGER.debug(
                "Repeat %d: I_off=%.2f, I_on=%.2f, ratio=%.6f",
                r + 1, I_off, I_on, I_on / I_off if I_off else float("nan"),
            )

            i_off_list.append(I_off)
            i_on_list.append(I_on)

            S_off = I_off - baseline
            S_on = I_on - baseline

            if S_off <= 0:
                raise RuntimeError(
                    f"Repeat {r + 1}: off-resonance signal ({I_off:.2f} counts) "
                    f"is at or below the configured camera baseline "
                    f"({baseline:.2f} counts) -- contrast cannot be computed. "
                    "Check the baseline value (Main Window > Camera Baseline) "
                    "against a fresh dark measurement, and confirm the "
                    "laser/MW state is what this point expects."
                )

            # Below this, the correction subtracts a value comparable to or
            # larger than what's left -- the corrected signal's reliability
            # is then dominated by how well the baseline itself was
            # measured, not by the real optical signal. Once per scan, not
            # per point, so a whole scan under marginal conditions logs
            # once rather than flooding the log.
            if S_off < baseline and not self._baseline_margin_warned:
                self._baseline_margin_warned = True
                LOGGER.warning(
                    "Baseline-corrected off-resonance signal (%.2f counts) is "
                    "below the baseline itself (%.2f counts) at repeat %d -- "
                    "the correction's result is only as reliable as the "
                    "baseline measurement.",
                    S_off, baseline, r + 1,
                )

            if S_on <= 0:
                LOGGER.warning(
                    "Repeat %d: on-resonance signal (%.2f counts) at or below "
                    "the camera baseline (%.2f counts) after correction; "
                    "contrast for this repeat may be negative or unreliable.",
                    r + 1, I_on, baseline,
                )

            signals.append(100.0 * S_on / S_off)

        # Raw means, deliberately NOT baseline-corrected -- unlike the
        # contrast in `signals` above. Kept raw because return_raw=True
        # callers, the live "Mean I_on / I_off" plot mode, and saved
        # metadata are meant to show what the camera actually measured.
        # This means the plotted I_on/I_off traces and the plotted
        # contrast are computed from different quantities once a baseline
        # is set -- by design, not an oversight.
        self._last_i_off = np.mean(i_off_list)
        self._last_i_on = np.mean(i_on_list)
        return np.mean(signals)

    # =====================================================
    # TRIGGERED FRAME ACQUISITION
    # =====================================================

    def acquire_triggered_frame(self, pulse, seq, repeat_index=None, frame_label=None):

        camera = self.hw["camera"]
        timing = self._timing

        t0 = time.time()

        tt0 = time.perf_counter() if timing else None
        pulse.load_sequence(seq)
        self._record_timing(repeat_index, frame_label, "load_sequence", tt0)

        tt0 = time.perf_counter() if timing else None
        pulse.reset_outputs()
        self._record_timing(repeat_index, frame_label, "reset_outputs", tt0)

        reset_delay_s = self.config.get("reset_delay_s", 0.010)
        tt0 = time.perf_counter() if timing else None
        time.sleep(reset_delay_s)
        self._record_timing(repeat_index, frame_label, "reset_delay_sleep", tt0)

        t1 = time.time()

        fire_timing = {} if timing else None

        def fire():
            fire_delay_s = self.config.get("fire_delay_s", 0.010)
            ft0 = time.perf_counter() if timing else None
            time.sleep(fire_delay_s)
            if timing:
                fire_timing["fire_delay_sleep"] = (ft0, time.perf_counter() - ft0)
            ft0 = time.perf_counter() if timing else None
            # Exactly one gate per triggered frame -- see
            # SwabianPulseStreamer.run() for why n_runs=1 is required now
            # that the camera is armed for the whole scan (a looping
            # sequence's stray repetition can otherwise fill an
            # already-armed buffer between frames).
            pulse.run(n_runs=1)
            # Count only (for the scan's end line); no effect on timing.
            self.sequences_streamed = getattr(self, "sequences_streamed", 0) + 1
            if timing:
                fire_timing["pulse_run"] = (ft0, time.perf_counter() - ft0)

        trigger_thread = threading.Thread(target=fire, daemon=True)
        trigger_thread.start()

        t2 = time.time()

        tt0 = time.perf_counter() if timing else None
        if self._acquisition_open and hasattr(camera, "grab_external_frame"):
            # Camera already armed for the whole scan (see
            # begin_camera_acquisition) -- just wait for the next
            # trigger, no per-frame arm/disarm.
            frame = camera.grab_external_frame(timeout_ms=10000)
            self._record_timing(repeat_index, frame_label, "grab_external_frame", tt0)
        else:
            frame = camera.snap_external_trigger()
            self._record_timing(repeat_index, frame_label, "snap_external_trigger", tt0)
        snap_t_start_rel = (tt0 - self._timing_epoch) if timing else None

        t3 = time.time()

        tt0 = time.perf_counter() if timing else None
        trigger_thread.join()
        self._record_timing(repeat_index, frame_label, "trigger_thread_join", tt0)

        if timing:
            for stage, (fstart, fdur) in fire_timing.items():
                self._timing_log.append({
                    "repeat_index": repeat_index,
                    "frame": frame_label,
                    "stage": stage,
                    "t_start_rel_s": fstart - self._timing_epoch,
                    "duration_s": fdur,
                })

            self._merge_camera_log(repeat_index, frame_label, snap_t_start_rel)

        LOGGER.debug(
            "Triggered frame timings: reset=%.3fs, thread=%.3fs, "
            "camera=%.3fs, total=%.3fs",
            t1 - t0,
            t2 - t1,
            t3 - t2,
            t3 - t0,
        )

        return frame
    # =====================================================
    # SCAN EXPERIMENT HOOKS
    # =====================================================

    def set_scan_point(self, frequency):
        mw = self.hw["microwave"]
        timing = self._timing

        if not getattr(self, "_modulation_off_sent", False):
            # CW ODMR: no FM left on from the lock-in camera's FM mode
            # (MODL 0, once per experiment, before the first point's RF on).
            off = getattr(mw, "modulation_off", None)
            if callable(off):
                off()
                LOGGER.debug("SG386 modulation off (MODL 0) before the ODMR scan")
            self._modulation_off_sent = True

        t0 = time.perf_counter() if timing else None
        mw.set_frequency(frequency)
        self._record_timing(None, None, "visa_set_frequency", t0)

        mw_settle_s = self.config.get("mw_settle_s", 0.0)
        time.sleep(mw_settle_s)

        power_dbm = self.config.get("mw_power_dbm", -10)

        if hasattr(mw, "set_power"):
            t0 = time.perf_counter() if timing else None
            mw.set_power(power_dbm)
            self._record_timing(None, None, "visa_set_power_initial", t0)

        if hasattr(mw, "rf_on"):
            t0 = time.perf_counter() if timing else None
            mw.rf_on()
            self._record_timing(None, None, "visa_rf_on", t0)

    def acquire_frame(self):
        """Acquire the OFF/ON camera-frame pairs for one configured point.

        MW on/off is gated entirely by channel 2 (the fast switch) via
        build_sequence()'s mw_on argument -- the SG386 itself stays at
        set_scan_point()'s frequency/power for the whole point, no
        per-frame VISA power write.
        """
        pulse = self.hw["pulse_streamer"]

        repeats = self.config.get("repeats", 1)
        frames = []

        for r in range(repeats):
            frame_off, frame_on = self.acquire_repeat_pair(pulse, r)
            frames.append(np.stack((frame_off, frame_on)))

        return np.stack(frames)

    def acquire_repeat_pair(self, pulse, repeat_index):
        """Acquire and return one OFF/ON pair, preserving timing diagnostics."""
        timing = self._timing
        repeat_t0 = time.perf_counter() if timing else None
        seq_off = self.build_sequence(mw_on=False)
        off_t0 = time.perf_counter() if timing else None
        frame_off = self.acquire_triggered_frame(
            pulse, seq_off, repeat_index=repeat_index, frame_label="off"
        )
        seq_on = self.build_sequence(mw_on=True)
        on_t0 = time.perf_counter() if timing else None
        frame_on = self.acquire_triggered_frame(
            pulse, seq_on, repeat_index=repeat_index, frame_label="on"
        )
        if timing:
            self._timing_log.append({
                "repeat_index": repeat_index,
                "frame": None,
                "stage": "off_on_gap",
                "t_start_rel_s": off_t0 - self._timing_epoch,
                "duration_s": on_t0 - off_t0,
            })
            self._timing_log.append({
                "repeat_index": repeat_index,
                "frame": None,
                "stage": "repeat_total",
                "t_start_rel_s": repeat_t0 - self._timing_epoch,
                "duration_s": time.perf_counter() - repeat_t0,
            })
        return frame_off, frame_on

    # =====================================================
    # SINGLE ODMR POINT (backward-compatible convenience API)
    # =====================================================

    def acquire_configured_point(self, frequency, return_raw=False):
        """Acquire one point with camera settings configured by the caller."""
        self.set_scan_point(frequency)
        frame = self.acquire_frame()
        signal = self.process_frame(frame)

        if return_raw:
            return signal, self._last_i_off, self._last_i_on

        return signal

    def acquire_pixel_statistics(self, frequency):
        """Acquire one frequency's repeats and return pixel-wise mean, SD, N.

        Repeat images are normalized as soon as their OFF/ON pair arrives and
        then discarded.  The scalar return values retain the legacy display
        convention (mean of per-repeat scalar contrasts and raw image means).
        """
        self.set_scan_point(frequency)
        pulse = self.hw["pulse_streamer"]
        repeats = int(self.config.get("repeats", 1))
        baseline = float(self.config.get("baseline_counts", 0.0))
        mean = m2 = None
        i_off_values = []
        i_on_values = []
        scalar_values = []
        count = 0
        invalid_pixels_encountered = 0
        repaired_pixels = 0
        self.last_pixel_repair_diagnostics = {
            "invalid_pixels_encountered": 0,
            "repaired_pixels": 0,
        }
        for repeat_index in range(repeats):
            raw_off, raw_on = self.acquire_repeat_pair(pulse, repeat_index)
            frame_off = np.asarray(raw_off, dtype=np.float64)
            frame_on = np.asarray(raw_on, dtype=np.float64)
            try:
                sample, invalid_count, repaired_count = normalize_odmr_pair_per_pixel(
                    frame_off, frame_on, baseline
                )
            except InvalidPixelNeighborhoodError as error:
                invalid_pixels_encountered += error.invalid_count
                self.last_pixel_repair_diagnostics = {
                    "invalid_pixels_encountered": invalid_pixels_encountered,
                    "repaired_pixels": repaired_pixels,
                }
                raise
            invalid_pixels_encountered += invalid_count
            repaired_pixels += repaired_count
            self.last_pixel_repair_diagnostics = {
                "invalid_pixels_encountered": invalid_pixels_encountered,
                "repaired_pixels": repaired_pixels,
            }
            count += 1
            if mean is None:
                mean = sample.copy()
                m2 = np.zeros_like(sample, dtype=np.float64)
            else:
                delta = sample - mean
                mean += delta / count
                m2 += delta * (sample - mean)
            i_off_values.append(self._mean_fluorescence(frame_off))
            i_on_values.append(self._mean_fluorescence(frame_on))
            off_scalar = i_off_values[-1] - baseline
            on_scalar = i_on_values[-1] - baseline
            if off_scalar <= 0:
                raise RuntimeError("Off-resonance signal is at or below camera baseline.")
            scalar_values.append(100.0 * on_scalar / off_scalar)
        if count == 0:
            raise RuntimeError("No ODMR repeats were successfully acquired.")
        self._last_i_off = float(np.mean(i_off_values))
        self._last_i_on = float(np.mean(i_on_values))
        sd = np.sqrt(m2 / (count - 1)) if count > 1 else np.zeros_like(mean)
        return (
            float(np.mean(scalar_values)), mean, sd, count,
            invalid_pixels_encountered, repaired_pixels,
        )

    def acquire_point(self, frequency, return_raw=False):
        """Backward-compatible one-point acquisition with exclusive access."""
        with exclusive_camera_access(self.hw["camera"]):
            self.configure_acquisition()
            return self.acquire_configured_point(frequency, return_raw=return_raw)
