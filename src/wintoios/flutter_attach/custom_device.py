"""Manage `~/.flutter_custom_devices.json` so VS Code and Android Studio see the iPhone."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

DEFAULT_CUSTOM_DEVICE_ID = "wintoios-iphone"


def custom_devices_file_path() -> Path:
    """Return Flutter's custom devices JSON path (`~/.flutter_custom_devices.json`)."""
    return Path.home() / ".flutter_custom_devices.json"


def enable_flutter_custom_devices() -> tuple[bool, str]:
    """Run `flutter config --enable-custom-devices`."""
    flutter_exe = shutil.which("flutter") or "flutter"
    proc = subprocess.run(
        [flutter_exe, "config", "--enable-custom-devices"],
        capture_output=True,
        text=True,
        check=False,
    )
    msg = (proc.stdout or proc.stderr or "").strip()
    return proc.returncode == 0, msg


def _load_custom_devices_payload(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"custom-devices": []}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return {"custom-devices": []}
    devices = data.get("custom-devices")
    if not isinstance(devices, list):
        data["custom-devices"] = []
    return data


def build_custom_device_entry(
    *,
    device_id: str = DEFAULT_CUSTOM_DEVICE_ID,
    label: str = "iPhone (winToIOSFlutter)",
    ios_version: str = "iOS",
    udid: str | None = None,
    python_executable: str | None = None,
) -> dict[str, Any]:
    """Construct a schema-valid entry for Flutter's `custom-devices.schema.json`.

    Note: Flutter's `CustomDeviceConfig.fromJson` only permits `platform` to be
    `null`, `"linux-arm64"`, or `"linux-x64"`. Setting `"linux-arm64"` keeps the
    config schema-valid while delegating install/run/port-forwarding to winToIOSFlutter.
    """
    py = python_executable or sys.executable
    cmd_prefix = [py] if getattr(sys, "frozen", False) and not python_executable else [py, "-m", "wintoios.cli.app"]
    udid_args = ["--udid", udid] if udid else []
    sdk_label = f"iOS {ios_version} (winToIOSFlutter USB)" if ios_version else "iOS (winToIOSFlutter)"

    return {
        "id": device_id,
        "label": label,
        "sdkNameAndVersion": sdk_label,
        "platform": "linux-arm64",
        "enabled": True,
        "ping": [*cmd_prefix, "_custom-ping", *udid_args],
        "pingSuccessRegex": "WINTOIOS_DEVICE_ONLINE",
        "postBuild": None,
        "uninstall": [*cmd_prefix, "_custom-uninstall"],
        "install": [
            *cmd_prefix,
            "_custom-install",
            "--bundle-dir",
            "${localPath}",
            *udid_args,
        ],
        "runDebug": [*cmd_prefix, "_custom-run", *udid_args],
        "forwardPort": [
            *cmd_prefix,
            "_custom-forward",
            *udid_args,
            "--host-port",
            "${hostPort}",
            "--device-port",
            "${devicePort}",
        ],
        "forwardPortSuccessRegex": "WINTOIOS_FORWARD_READY",
        "screenshot": [*cmd_prefix, "_custom-screenshot", *udid_args],
    }


def register_custom_device(
    *,
    device_id: str = DEFAULT_CUSTOM_DEVICE_ID,
    label: str = "iPhone (winToIOSFlutter)",
    ios_version: str = "",
    udid: str | None = None,
    config_path: Path | None = None,
    run_flutter_enable: bool = True,
) -> tuple[Path, bool, str]:
    """Register or update the `winToIOSFlutter` device in `~/.flutter_custom_devices.json`."""
    enabled_ok, enabled_msg = (True, "")
    if run_flutter_enable:
        enabled_ok, enabled_msg = enable_flutter_custom_devices()

    target = config_path or custom_devices_file_path()
    payload = _load_custom_devices_payload(target)
    devices: list[dict[str, Any]] = [
        entry for entry in payload["custom-devices"] if entry.get("id") != device_id
    ]
    devices.append(
        build_custom_device_entry(
            device_id=device_id,
            label=label,
            ios_version=ios_version,
            udid=udid,
        )
    )
    payload["custom-devices"] = devices
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return target, enabled_ok, enabled_msg


def unregister_custom_device(
    *,
    device_id: str = DEFAULT_CUSTOM_DEVICE_ID,
    config_path: Path | None = None,
) -> tuple[Path, bool]:
    """Remove `device_id` from `~/.flutter_custom_devices.json`."""
    target = config_path or custom_devices_file_path()
    if not target.is_file():
        return target, False
    payload = _load_custom_devices_payload(target)
    before = len(payload["custom-devices"])
    payload["custom-devices"] = [
        entry for entry in payload["custom-devices"] if entry.get("id") != device_id
    ]
    removed = len(payload["custom-devices"]) < before
    target.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return target, removed


def get_custom_device_status(
    *,
    device_id: str = DEFAULT_CUSTOM_DEVICE_ID,
    config_path: Path | None = None,
) -> dict[str, Any]:
    """Return whether `device_id` is currently registered in `~/.flutter_custom_devices.json`."""
    target = config_path or custom_devices_file_path()
    if not target.is_file():
        return {"registered": False, "path": str(target), "entry": None}
    payload = _load_custom_devices_payload(target)
    entry = next(
        (item for item in payload["custom-devices"] if item.get("id") == device_id),
        None,
    )
    return {"registered": entry is not None, "path": str(target), "entry": entry}
