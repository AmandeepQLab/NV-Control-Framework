"""Lock-in camera (Heliotis heliCam C4) driver and simulator.

The camera is a second, independent detector next to the Andor ("camera"):
HardwareManager stores it as hardware["lockin_camera"], only if the
"lockInCamera" section of setupInfo.json exists. See CLAUDE.md
"Lock-in camera (heliCam C4)".
"""

from hardware.lockin_camera.settings import (  # noqa: F401
    LedSettings,
    LockInCameraError,
    LockInSettings,
    LockInTimeout,
)
