"""Dart VM Service URI log matching, USB attach + hot reload, and Flutter custom-device integration."""

from __future__ import annotations

from wintoios.flutter_attach.attach import (
    AttachError,
    attach_and_debug,
    launch_and_wait_for_vm_service,
    spawn_flutter_attach,
)
from wintoios.flutter_attach.custom_device import (
    custom_devices_file_path,
    enable_flutter_custom_devices,
    get_custom_device_status,
    register_custom_device,
    unregister_custom_device,
)
from wintoios.flutter_attach.vm_service import (
    VM_SERVICE_URI_REGEX,
    VMServiceMatch,
    detect_untrusted_developer_hint,
    parse_vm_service_uri,
)

__all__ = [
    "AttachError",
    "VMServiceMatch",
    "VM_SERVICE_URI_REGEX",
    "attach_and_debug",
    "custom_devices_file_path",
    "detect_untrusted_developer_hint",
    "enable_flutter_custom_devices",
    "get_custom_device_status",
    "launch_and_wait_for_vm_service",
    "parse_vm_service_uri",
    "register_custom_device",
    "spawn_flutter_attach",
    "unregister_custom_device",
]
