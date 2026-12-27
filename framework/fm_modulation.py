"""FM lock-in: the microwave frequency alternates between f + Δ and f - Δ
at the lock-in reference frequency, so the camera demodulates
S(f + Δ) - S(f - Δ). GUI-free.

Why: the C4's noise is dominated by a common-mode fluctuation of the NV
signal (laser intensity and pointing). With the carrier f on the ODMR line
and Δ about half its width, the two half periods sit on the line's two
opposite slopes; the common mode cancels within each period, and the MW is
on all the time (no on/off DC step). The signal is zero at the line centre
and changes sign across it (a dispersive curve).

Wiring: Pulse Streamer analog output A0 ("fmModulation" in
pulseGenerator.analogchannelNames / analogchannelValues, setupInfo.json)
-> SG386 rear-panel MOD IN (BNC, 100 kΩ, +-1 V = full-scale deviation).
A0 is +V_fm in the first half of each reference period P and -V_fm in the
second half (framework/lockin_reference.build_reference_loop()).

SG386 (SG380 manual, Remote Programming): TYPE 1 (FM), MFNC 5 (external),
COUP 1 (DC), FDEV = Δ x (1 V / V_fm) (FDEV is the deviation at +-1 V), then
MODL 1. modulation_off() (MODL 0) whenever FM ends, and before every
measurement that is not FM (Andor ODMR, Zero Field, the MW chop) and at
shutdown.

FDEV limits: the SG386 table (SG380 manual, Table 11 "FM Modulation vs.
Frequency for SG386"), see max_fm_deviation_hz().
"""

from __future__ import annotations

import logging
import math

LOGGER = logging.getLogger(__name__)

# Analog channel name in setupInfo.json's pulseGenerator.analogchannelNames.
FM_CHANNEL_NAME = "fmModulation"

DEFAULT_DEVIATION_HZ = 8.061e6
DEFAULT_AMPLITUDE_V = 1.0
AMPLITUDE_MIN_V = 0.0
AMPLITUDE_MAX_V = 1.0       # the Pulse Streamer's analog range and the SG386's full scale

# SG386 commands.
TYPE_FM = 1
MFNC_EXTERNAL = 5
COUP_DC = 1
TYPE_NAMES = {0: "AM", 1: "FM", 2: "PhiM", 3: "Sweep", 4: "Pulse", 5: "Blank", 6: "IQ"}
MFNC_NAMES = {0: "sine", 1: "ramp", 2: "triangle", 3: "square", 4: "noise", 5: "external"}
COUP_NAMES = {0: "AC", 1: "DC"}

# SG380 manual, Table 11 (SG386): (upper band edge in Hz, max FDEV in Hz),
# each band "lower < fc <= upper". Below 93.75 MHz: the smaller of fc and
# 96 MHz - fc. 6.075-8.1 GHz needs option 2 (frequency doubler).
LOW_BAND_EDGE_HZ = 93.75e6
SG386_FM_BANDS = (
    (189.84375e6, 1e6),
    (379.6875e6, 2e6),
    (759.375e6, 4e6),
    (1.51875e9, 8e6),
    (3.0375e9, 16e6),
    (6.075e9, 32e6),
    (8.1e9, 64e6),
)


def max_fm_deviation_hz(carrier_hz):
    """The SG386's largest FDEV at *carrier_hz* (SG380 manual, Table 11)."""
    fc = float(carrier_hz)
    if not math.isfinite(fc) or fc <= 0:
        raise ValueError(f"Carrier frequency must be positive, not {carrier_hz!r}")
    if fc <= LOW_BAND_EDGE_HZ:
        return min(fc, 96e6 - fc)
    for upper, deviation in SG386_FM_BANDS:
        if fc <= upper:
            return deviation
    raise ValueError(f"Carrier {fc / 1e9:g} GHz is above the SG386's range")


def fdev_setting_hz(deviation_hz, amplitude_v):
    """FDEV to set so that +-*amplitude_v* on MOD IN gives +-*deviation_hz*
    (FDEV is the deviation at the full-scale +-1 V)."""
    return float(deviation_hz) * (1.0 / float(amplitude_v))


def fm_problem(deviation_hz, amplitude_v, carriers_hz):
    """Why FM with this deviation and A0 amplitude can't run at every
    carrier in *carriers_hz*, or None."""
    try:
        v = float(amplitude_v)
        d = float(deviation_hz)
    except (TypeError, ValueError):
        return "FM deviation and V_fm must be numbers."
    if not math.isfinite(v) or not AMPLITUDE_MIN_V < v <= AMPLITUDE_MAX_V:
        return (f"V_fm {amplitude_v!r} V is outside {AMPLITUDE_MIN_V:g}-{AMPLITUDE_MAX_V:g} V "
                "(0 V would give no modulation).")
    if not math.isfinite(d) or d <= 0:
        return f"FM deviation must be positive, not {deviation_hz!r} Hz."
    fdev = fdev_setting_hz(d, v)
    for carrier in carriers_hz:
        try:
            limit = max_fm_deviation_hz(carrier)
        except ValueError as error:
            return str(error)
        if fdev > limit * (1 + 1e-12):
            scaled = "" if v == 1.0 else (f" (deviation {d / 1e6:g} MHz at V_fm {v:g} V "
                                          f"needs FDEV {fdev / 1e6:g} MHz)")
            return (f"FM deviation too large: FDEV {fdev / 1e6:g} MHz{scaled} exceeds the "
                    f"SG386 limit of {limit / 1e6:g} MHz at {float(carrier) / 1e9:.6f} GHz "
                    "(SG380 manual, Table 11).")
    return None


def configure_fm(microwave, fdev_hz):
    """TYPE 1, MFNC 5, COUP 1, FDEV, MODL 1, in that order."""
    microwave.set_modulation_type(TYPE_FM)
    microwave.set_modulation_function(MFNC_EXTERNAL)
    microwave.set_modulation_coupling(COUP_DC)
    microwave.set_fm_deviation(float(fdev_hz))
    microwave.set_modulation_enabled(True)


def supports_fm(microwave):
    return all(callable(getattr(microwave, name, None)) for name in (
        "set_modulation_type", "set_modulation_function", "set_modulation_coupling",
        "set_fm_deviation", "set_modulation_enabled"))


def modulation_off(microwave, why=""):
    """MODL 0 on a microwave that has it. Never raises; returns True if
    sent, False if it failed, None if the driver has no modulation."""
    if microwave is None:
        return None
    off = getattr(microwave, "modulation_off", None)
    if not callable(off):
        return None
    try:
        off()
    except Exception as error:
        LOGGER.error("SG386 MODL 0 failed%s: %r", f" ({why})" if why else "", error)
        return False
    LOGGER.debug("SG386 modulation off (MODL 0)%s", f": {why}" if why else "")
    return True


def read_modulation(microwave):
    """{"MODL", "TYPE", "MFNC", "FDEV", "COUP"} read back, plus
    "source" ("read back" / "read-back failed: ..." / "not readable")."""
    reader = getattr(microwave, "read_modulation", None)
    if not callable(reader):
        return {"source": "not readable"}
    try:
        values = dict(reader())
    except Exception as error:
        LOGGER.warning("SG386 modulation read-back failed: %r", error)
        return {"source": f"read-back failed: {error!r}"}
    values["source"] = "read back"
    return values


def read_back_text(values):
    """"MODL 1, TYPE FM, MFNC external, FDEV 8.061 MHz, COUP DC (read back)"."""
    if not values or values.get("source") != "read back":
        return f"SG386 modulation {(values or {}).get('source', 'not read')}"
    fdev = values.get("FDEV")
    return (f"MODL {values.get('MODL')}, TYPE {TYPE_NAMES.get(values.get('TYPE'), values.get('TYPE'))}, "
            f"MFNC {MFNC_NAMES.get(values.get('MFNC'), values.get('MFNC'))}, "
            f"FDEV {'?' if fdev is None else f'{fdev / 1e6:.6g} MHz'}, "
            f"COUP {COUP_NAMES.get(values.get('COUP'), values.get('COUP'))} (read back)")


def fm_read_back_problem(values, fdev_hz):
    """Why the read-back does not show external DC FM at *fdev_hz*, or None."""
    if not values or values.get("source") != "read back":
        return None   # nothing to compare (logged where it was read)
    expected = {"MODL": 1, "TYPE": TYPE_FM, "MFNC": MFNC_EXTERNAL, "COUP": COUP_DC}
    wrong = [f"{k} {values.get(k)} (expected {v})" for k, v in expected.items()
             if values.get(k) != v]
    fdev = values.get("FDEV")
    if fdev is None or abs(float(fdev) - fdev_hz) > max(1.0, 1e-6 * fdev_hz):
        wrong.append(f"FDEV {fdev} Hz (expected {fdev_hz:g})")
    return ", ".join(wrong) or None
