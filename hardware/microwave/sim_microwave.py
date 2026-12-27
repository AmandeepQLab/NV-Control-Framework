"""
=====================================================
Simulated Microwave Source
-----------------------------------------------------
Software-only stand-in for SG386, matching its public
surface so experiment code cannot tell the difference.

Used for development and testing away from the lab.

Author:
    Amandeep + ChatGPT
=====================================================
"""


import logging

LOGGER = logging.getLogger(__name__)


class SimMicrowave:

    # =================================================
    # INITIALIZATION
    # =================================================

    def __init__(self, address=None, port=None):

        self.address = address
        self.port = port

        self.connected = False

        # Defaults chosen so a SimCamera reading these before any
        # set_frequency()/set_power() call sees a sane "RF off, at
        # resonance" state rather than None.
        self.frequency = 2.87e9
        self.power = 0

        self.rf_enabled = False

        # Modulation state, as the SG386's TYPE/MFNC/COUP/FDEV/MODL (the
        # instrument's power-on defaults: FM, sine, AC, 1 kHz, off).
        self.modulation = {"MODL": 0, "TYPE": 1, "MFNC": 0, "FDEV": 1e3, "COUP": 0}
        # Every modulation command sent, in order (tests).
        self.modulation_commands = []

    # =================================================
    # CONNECTION
    # =================================================

    def connect(self):

        self.connected = True

        LOGGER.debug("Connected (simulated)%s", f" at {self.address}" if self.address else "")

    def close(self):

        self.connected = False

    # =================================================
    # FREQUENCY
    # =================================================

    def set_frequency(self, frequency_hz):

        self.frequency = frequency_hz

    def get_frequency(self):

        return self.frequency

    # =================================================
    # POWER
    # =================================================

    def set_power(self, power_dbm):

        self.power = power_dbm

    def get_power(self):

        return self.power

    # =================================================
    # RF OUTPUT
    # =================================================

    def rf_on(self):

        self.rf_enabled = True

    def rf_off(self):

        self.rf_enabled = False

    def is_rf_on(self):

        return self.rf_enabled

    # =================================================
    # MODULATION (same commands as SG386)
    # =================================================

    def _modulation_command(self, key, value):
        self.modulation[key] = value
        self.modulation_commands.append(f"{key} {value:g}" if isinstance(value, float)
                                        else f"{key} {value}")

    def set_modulation_type(self, value):
        self._modulation_command("TYPE", int(value))

    def set_modulation_function(self, value):
        self._modulation_command("MFNC", int(value))

    def set_modulation_coupling(self, value):
        self._modulation_command("COUP", int(value))

    def set_fm_deviation(self, deviation_hz):
        self._modulation_command("FDEV", float(deviation_hz))

    def set_modulation_enabled(self, enabled):
        self._modulation_command("MODL", 1 if enabled else 0)

    def modulation_off(self):
        self.set_modulation_enabled(False)

    def read_modulation(self):
        return dict(self.modulation)

    def fm_active(self):
        """External FM on (MODL 1, TYPE FM, MFNC external): the deviation
        in Hz at +1 V on MOD IN, else None."""
        m = self.modulation
        if m["MODL"] == 1 and m["TYPE"] == 1 and m["MFNC"] == 5:
            return float(m["FDEV"])
        return None
