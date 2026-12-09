"""Platform capability detection for transport selection.

The native USB TMC channel in :mod:`dho_capture.usbtmc` talks to the Windows
WinUSB driver through ``ctypes`` and therefore only runs on Windows. On Linux
and macOS the same device is reached through PyVISA (``pyvisa-py`` + ``PyUSB``
+ ``libusb``), which works on all three platforms.
"""

from __future__ import annotations

import sys


def os_name() -> str:
    """Return a short platform name: ``windows``, ``linux``, ``macos`` or ``other``."""
    if sys.platform.startswith("win"):
        return "windows"
    if sys.platform.startswith("linux"):
        return "linux"
    if sys.platform == "darwin":
        return "macos"
    return "other"


def native_usb_supported() -> bool:
    """The dependency-free WinUSB TMC channel is Windows-only."""
    return os_name() == "windows"


def usb_driver_hint() -> str:
    """Return a platform-specific hint for making the scope visible over USB."""
    name = os_name()
    if name == "windows":
        return (
            "Windows: bind the scope USB DEVICE interface to WinUSB (e.g. with Zadig) "
            "or install pyvisa + pyvisa-py + pyusb with a libusb-1.0 DLL "
            "(pip install libusb-package)."
        )
    if name == "linux":
        return (
            "Linux: install pyvisa + pyvisa-py + pyusb and libusb-1.0 "
            "(e.g. apt install libusb-1.0-0), and add a udev rule so your user "
            "can access the device without root."
        )
    if name == "macos":
        return (
            "macOS: install pyvisa + pyvisa-py + pyusb and libusb "
            "(brew install libusb)."
        )
    return "Install pyvisa + pyvisa-py + pyusb and a libusb-1.0 backend."


def summary() -> dict[str, object]:
    """Return a small capability report used by ``list-usb`` and diagnostics."""
    return {
        "platform": os_name(),
        "native_usb": native_usb_supported(),
    }
