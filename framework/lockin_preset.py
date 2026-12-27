"""Lock-in Camera window presets: the window's user settings as one JSON
file. GUI-free (gui/lockin_presets.py maps them to the controls).

A preset is one JSON object (indent 2):

    {"schema": "nvcontrol.lockin_preset", "version": 1,
     "saved": ISO time, "app_commit": git short hash or null,
     "name": ..., "notes": ...,
     "reference":     {...}, "triggering": {...}, "camera": {...},
     "mw_modulation": {...}, "sweep": {...}, "analysis": {...}}

The groups follow the GUI; key names and units follow the burst JSON and
the sweep HDF5 metadata where they exist (LockInSettings names), with the
unit in the key where the GUI shows one (f_ref_hz, fm_deviation_mhz,
mw_frequency_ghz). Nothing from setupInfo.json (channel numbers, device
addresses), no background, no data.

read_settings_file() also takes settings from a lock-in ODMR sweep (.h5 or
its .json sidecar) or a saved burst's .json sidecar, converted to the same
form (preset_from_metadata()), so a past run can be repeated.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
from datetime import datetime
from pathlib import Path

LOGGER = logging.getLogger(__name__)

SCHEMA = "nvcontrol.lockin_preset"
VERSION = 1
GROUPS = ("reference", "triggering", "camera", "mw_modulation", "sweep", "analysis")
HEADER_KEYS = ("schema", "version", "saved", "app_commit", "name", "notes")

# Default folder (relative to the repository root); NV_CONTROL_LOCKIN_PRESET_DIR
# overrides it (tests point it at a temporary folder).
PRESET_DIR_ENV = "NV_CONTROL_LOCKIN_PRESET_DIR"
REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DIRECTORY = REPO_ROOT / "config" / "lockin_presets"
LAST_FILE_NAME = "_last.json"
RECENT_COUNT = 5

# Where the settings of a file came from (read_settings_file()).
SOURCE_PRESET = "preset"
SOURCE_SWEEP = "lock-in ODMR sweep"
SOURCE_BURST = "burst"


class PresetError(ValueError):
    """A file that can't be used as settings (the message says why)."""


def default_directory() -> Path:
    override = os.environ.get(PRESET_DIR_ENV)
    return Path(override) if override else DEFAULT_DIRECTORY


def default_file_name(mode, when=None):
    """lockin_<mode>_<yyyymmdd_hhmm>.json (mode: "chop", "fm" or "off")."""
    when = when or datetime.now()
    return f"lockin_{mode}_{when.strftime('%Y%m%d_%H%M')}.json"


def git_short_hash():
    """The repository's short commit hash, or None (no git, not a repo)."""
    try:
        result = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=REPO_ROOT,
                                capture_output=True, text=True, timeout=5)
    except Exception as error:
        LOGGER.debug("git rev-parse failed: %r", error)
        return None
    text = result.stdout.strip()
    return text if result.returncode == 0 and text else None


def make_preset(groups, name="", notes="", when=None, commit=None):
    """The JSON object of a preset: header, then the groups in GUI order."""
    preset = {"schema": SCHEMA, "version": VERSION,
              "saved": (when or datetime.now()).isoformat(timespec="seconds"),
              "app_commit": commit, "name": name or "", "notes": notes or ""}
    for group in GROUPS:
        if group in groups:
            preset[group] = groups[group]
    return preset


def write_preset(path, preset):
    """Write *preset* as UTF-8 JSON, indent 2 (the folder is created)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(preset, indent=2, ensure_ascii=False) + "\n"
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)
    return path


def check_header(preset):
    """Why *preset* can't be read by this version, or None."""
    if not isinstance(preset, dict):
        return "Not a preset: the file does not hold a JSON object."
    schema = preset.get("schema")
    if schema != SCHEMA:
        return f"Not a lock-in preset: schema {schema!r}, expected {SCHEMA!r}."
    version = preset.get("version")
    if not isinstance(version, int) or isinstance(version, bool):
        return f"Preset version {version!r} is not a whole number."
    if version > VERSION:
        return (f"Preset version {version} is newer than this app supports "
                f"(version {VERSION}); update NV Control to load it.")
    if version < 1:
        return f"Preset version {version} is not valid."
    return None


# ---------------------------------------------------------------------------
# settings from a past run's metadata
# ---------------------------------------------------------------------------


def _ghz(hz):
    return None if hz is None else float(hz) / 1e9


def preset_from_metadata(meta):
    """Preset groups from a sweep's / burst's metadata (lockin_settings,
    mw_chop, sweep_settings, theta, ROI). Keys the metadata does not have
    are left out (the window keeps its value for them)."""
    meta = meta or {}
    groups = {}
    s = meta.get("lockin_settings")
    if isinstance(s, dict):
        quarter = s.get("quarter_period") or {}
        groups["reference"] = _drop_none({
            "source": s.get("reference_source"),
            "input": s.get("reference_input"),
            "f_ref_hz": s.get("reference_frequency_hz"),
            "expected_deviation_percent": s.get("expected_deviation_percent"),
            "time_shift_us": s.get("time_shift_us"),
        })
        triggering = {"recording_trigger": s.get("recording_trigger")}
        if quarter:
            triggering.update(_drop_none({
                "quarter_period": quarter.get("enabled"),
                "start_trigger_divider": quarter.get("divider"),
                "start_trigger_offset_us": (None if quarter.get("offset_ns") is None
                                            else quarter["offset_ns"] / 1000.0),
            }))
        groups["triggering"] = triggering
        camera = _drop_none({
            "n_periods": s.get("n_periods"),
            "blank_periods": s.get("blank_periods"),
            "burst_frames": s.get("burst_frames"),
            "sensitivity": s.get("sensitivity"),
            "coupling": s.get("coupling"),
            "fetch_timeout_s": s.get("fetch_timeout_s"),
            "settle_s": s.get("settle_s"),
        })
        led = s.get("led") or meta.get("led_settings")
        if isinstance(led, dict):
            camera["led"] = _drop_none({
                "enabled": led.get("enabled"),
                "frequency_hz": led.get("frequency_hz"),
                "amplitude_percent": led.get("amplitude_percent"),
                "offset_percent": led.get("offset_percent"),
            })
        groups["camera"] = camera
    mw = meta.get("mw_chop")
    if isinstance(mw, dict):
        if mw.get("enabled"):
            groups["mw_modulation"] = _drop_none({
                "enabled": True,
                "mode": mw.get("mode") or "chop",
                "phase_deg": mw.get("phase_deg"),
                "mw_frequency_ghz": _ghz(mw.get("frequency_requested_hz")),
                "mw_power_dbm": mw.get("power_requested_dbm"),
                "fm_deviation_mhz": (None if mw.get("fm_deviation_hz") is None
                                     else mw["fm_deviation_hz"] / 1e6),
                "fm_amplitude_v": mw.get("fm_amplitude_v"),
            })
        else:
            groups["mw_modulation"] = {"enabled": False}
    sweep = meta.get("sweep_settings")
    if isinstance(sweep, dict):
        groups["sweep"] = _drop_none({
            "start_ghz": _ghz(sweep.get("start_hz")),
            "stop_ghz": _ghz(sweep.get("stop_hz")),
            "points": sweep.get("points"),
            "dense": sweep.get("dense"),
            "dense_centre_ghz": _ghz(sweep.get("dense_centre_hz")),
            "dense_width_mhz": (None if sweep.get("dense_width_hz") is None
                                else sweep["dense_width_hz"] / 1e6),
            "dense_points": sweep.get("dense_points"),
            "sweeps": sweep.get("sweeps"),
            "settle_ms": sweep.get("settle_ms"),
            "background_every": sweep.get("background_every"),
        })
    analysis = {}
    theta_mode = meta.get("theta_mode") or (sweep or {}).get("theta_mode")
    if theta_mode is not None:
        analysis["theta_mode"] = theta_mode
    if meta.get("theta_deg") is not None:
        analysis["theta_deg"] = meta["theta_deg"]
    roi = meta.get("roi_px", "absent")
    if roi == "absent":
        roi = (meta.get("roi_frames") or {}).get("roi_px", "absent")
    if roi != "absent":
        analysis["roi_enabled"] = roi is not None
        if roi is not None:
            analysis["roi_px"] = [int(v) for v in roi]
    if analysis:
        groups["analysis"] = analysis
    return groups


def _drop_none(d):
    return {k: v for k, v in d.items() if v is not None}


def _read_h5_metadata(path):
    import h5py

    with h5py.File(path, "r") as f:
        text = f.attrs.get("metadata_json")
    if text is None:
        raise PresetError(f"{Path(path).name} has no metadata_json attribute "
                          "(not a lock-in ODMR sweep file).")
    if isinstance(text, bytes):
        text = text.decode("utf-8")
    return json.loads(text)


def read_settings_file(path):
    """(groups-or-preset, source kind) from *path*: a preset (.json), a
    lock-in ODMR sweep (.h5 or its .json sidecar) or a saved burst's .json
    sidecar. A preset is returned whole (header included); a sweep or burst
    as preset groups. PresetError if the file is none of these."""
    path = Path(path)
    try:
        if path.suffix.lower() in (".h5", ".hdf5"):
            meta = _read_h5_metadata(path)
            return preset_from_metadata(meta), SOURCE_SWEEP
        data = json.loads(path.read_text(encoding="utf-8"))
    except PresetError:
        raise
    except (OSError, ValueError) as error:
        raise PresetError(f"Can't read {path.name}: {error}") from error
    if not isinstance(data, dict):
        raise PresetError(f"{path.name} does not hold a JSON object.")
    if "schema" in data:
        return data, SOURCE_PRESET
    if data.get("format") == "nv_control.lockin_odmr" or "h5_file" in data:
        return preset_from_metadata(data), SOURCE_SWEEP
    if "lockin_settings" in data and "tiff_file" in data:
        return preset_from_metadata(data), SOURCE_BURST
    raise PresetError(f"{path.name} is neither a lock-in preset nor the metadata of a "
                      "lock-in ODMR sweep or burst.")


# ---------------------------------------------------------------------------
# comparing
# ---------------------------------------------------------------------------


def flatten(groups, prefix=""):
    """{"camera.led.enabled": True, ...} of nested groups."""
    flat = {}
    for key, value in (groups or {}).items():
        path = f"{prefix}{key}"
        if isinstance(value, dict):
            flat.update(flatten(value, path + "."))
        else:
            flat[path] = value
    return flat


def changes(old, new):
    """[(key, old, new)] for keys whose value differs (flattened)."""
    a, b = flatten(old), flatten(new)
    return [(key, a.get(key), b[key]) for key in b if a.get(key) != b[key]]


def changes_text(diff):
    """"reference.f_ref_hz: 1037 → 2000, ..." (or "no changes")."""
    if not diff:
        return "no changes"
    return ", ".join(f"{key}: {old!r} → {new!r}" for key, old, new in diff)
