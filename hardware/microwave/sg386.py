import logging
import pyvisa



LOGGER = logging.getLogger(__name__)

class SG386:

    def __init__(self, address, port=None):
        self.address = address
        self.port = port

        # VISA-LAN resource
        self.resource_name = f"TCPIP0::{address}::inst0::INSTR"

        self.rm = pyvisa.ResourceManager()
        self.inst = None

        self.frequency = None
        self.power = None

    def connect(self):
        self.inst = self.rm.open_resource(self.resource_name)
        self.inst.timeout = 5000

        idn = self.inst.query("*IDN?")
        self.idn = idn.strip()
        LOGGER.debug("Connected: %s", self.idn)
        
    def set_frequency(self, frequency_hz):
        self.frequency = frequency_hz
        self.inst.write(f"FREQ {frequency_hz} Hz")

    def get_frequency(self):
        return float(self.inst.query("FREQ?"))

    def set_power(self, power_dbm):
        self.power = power_dbm
        self.inst.write(f"AMPR {power_dbm} DBM")

    def get_power(self):
        return float(self.inst.query("AMPR?"))

    def rf_on(self):
        self.inst.write("ENBR 1")

    def rf_off(self):
        self.inst.write("ENBR 0")

    def is_rf_on(self):
        """RF (Type-N) output state, read back from the instrument."""
        return int(float(self.inst.query("ENBR?"))) == 1

    # ---- modulation (SG380 manual, Remote Programming: TYPE, MFNC, COUP,
    # FDEV, MODL). Used by the lock-in camera's FM mode
    # (framework/fm_modulation.py).

    def set_modulation_type(self, value):
        """TYPE i: 0 AM, 1 FM, 2 PhiM, 3 Sweep, 4 Pulse, 5 Blank, 6 IQ."""
        self.inst.write(f"TYPE {int(value)}")

    def set_modulation_function(self, value):
        """MFNC i (AM/FM/PhiM): 0 sine, 1 ramp, 2 triangle, 3 square,
        4 noise, 5 external (rear-panel MOD IN, +-1 V = full deviation)."""
        self.inst.write(f"MFNC {int(value)}")

    def set_modulation_coupling(self, value):
        """COUP i: coupling of the external modulation input, 0 AC, 1 DC."""
        self.inst.write(f"COUP {int(value)}")

    def set_fm_deviation(self, deviation_hz):
        """FDEV f: FM deviation in Hz (the peak deviation at +-1 V input
        with an external modulation function)."""
        self.inst.write(f"FDEV {float(deviation_hz)} Hz")

    def set_modulation_enabled(self, enabled):
        """MODL i: modulation off (0) / on (1)."""
        self.inst.write(f"MODL {1 if enabled else 0}")

    def modulation_off(self):
        """MODL 0."""
        self.set_modulation_enabled(False)

    def read_modulation(self):
        """MODL?, TYPE?, MFNC?, FDEV? (Hz), COUP? read back from the instrument."""
        return {
            "MODL": int(float(self.inst.query("MODL?"))),
            "TYPE": int(float(self.inst.query("TYPE?"))),
            "MFNC": int(float(self.inst.query("MFNC?"))),
            "FDEV": float(self.inst.query("FDEV?")),
            "COUP": int(float(self.inst.query("COUP?"))),
        }

    def close(self):
        if self.inst is not None:
            self.inst.close()
            self.inst = None
