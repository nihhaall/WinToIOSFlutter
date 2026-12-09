"""USB iOS device discovery, doctor diagnostics, DVT launch, log streaming, and port forwarding."""

from __future__ import annotations

from wintoios.device_bridge.bridge import (
    DeviceBridge,
    DeviceBridgeError,
    PortForwarder,
    find_free_local_port,
    pymobiledevice3_cmd,
)
from wintoios.device_bridge.doctor import DoctorReport, check_usbmux_service, run_doctor
from wintoios.device_bridge.models import DoctorCheck, IOSDevice, parse_ios_major_version

__all__ = [
    "DeviceBridge",
    "DeviceBridgeError",
    "DoctorCheck",
    "DoctorReport",
    "IOSDevice",
    "PortForwarder",
    "check_usbmux_service",
    "find_free_local_port",
    "parse_ios_major_version",
    "pymobiledevice3_cmd",
    "run_doctor",
]
