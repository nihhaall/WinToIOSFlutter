"""`winToIOSFlutter doctor` system, usbmuxd, device, Developer Mode, and DDI checks."""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass, field

from wintoios.device_bridge.bridge import DeviceBridge, DeviceBridgeError, _maybe_await, run_coro_sync
from wintoios.device_bridge.models import DoctorCheck, IOSDevice
from wintoios.github_builder.actions import GitHubBuilderError, resolve_github_token
from wintoios.github_builder.budget import (
    BUDGET_CAP_GUIDANCE,
    current_month_key,
    get_monthly_local_usage,
)
from wintoios.signer.zsign import find_rcodesign_binary, find_zsign_binary


@dataclass(slots=True)
class DoctorReport:
    checks: list[DoctorCheck] = field(default_factory=list)
    devices: list[IOSDevice] = field(default_factory=list)

    @property
    def all_required_ok(self) -> bool:
        return all(c.ok or c.optional for c in self.checks)


def check_usbmux_service() -> tuple[bool, str]:
    """Verify Windows Apple Mobile Device Service / usbmuxd availability."""
    if os.name == "nt":
        proc = subprocess.run(
            ["sc", "query", "Apple Mobile Device Service"],
            capture_output=True,
            text=True,
            check=False,
        )
        out = (proc.stdout or "") + (proc.stderr or "")
        if "RUNNING" in out.upper():
            return True, "Apple Mobile Device Service is running."
        if proc.returncode == 0:
            return (
                False,
                "Apple Mobile Device Service is installed but not running. "
                "Start it via Services (`services.msc`) or `net start \"Apple Mobile Device Service\"`.",
            )
        # Newer Apple Devices app on Windows may expose usbmuxd without legacy service name; verify socket!
    try:
        from pymobiledevice3 import usbmux

        run_coro_sync(_maybe_await(usbmux.list_devices()))
        return True, "usbmuxd socket is reachable."
    except Exception as exc:
        if os.name == "nt":
            return (
                False,
                f"usbmuxd is unreachable ({exc}). Install iTunes for Windows (classic installer) "
                "or the Apple Devices app from Microsoft Store and ensure Apple Mobile Device Service is running.",
            )
        return False, f"usbmuxd is unreachable ({exc}). Ensure `usbmuxd` daemon is running."


def _check_command_version(cmd: list[str], name: str, fix_hint: str) -> DoctorCheck:
    exe = shutil.which(cmd[0])
    if not exe:
        return DoctorCheck(
            name=name,
            ok=False,
            summary=f"`{cmd[0]}` was not found on PATH.",
            fix_hint=fix_hint,
        )
    resolved_cmd = [exe, *cmd[1:]]
    proc = subprocess.run(
        resolved_cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    first_line = (proc.stdout or proc.stderr or "").strip().splitlines()
    summary = first_line[0] if first_line else exe
    return DoctorCheck(
        name=name,
        ok=proc.returncode == 0,
        summary=summary,
        fix_hint="" if proc.returncode == 0 else fix_hint,
    )


def run_doctor(*, auto_mount_ddi: bool = True) -> DoctorReport:
    """Execute all `winToIOSFlutter doctor` environment and device diagnostics."""
    report = DoctorReport()

    report.checks.append(
        _check_command_version(
            ["flutter", "--version"],
            "Flutter SDK",
            "Install Flutter for Windows and add `<flutter>\\bin` to PATH: https://docs.flutter.dev/get-started/install/windows",
        )
    )
    report.checks.append(
        _check_command_version(
            ["git", "--version"],
            "Git",
            "Install Git for Windows: https://git-scm.com/download/win",
        )
    )

    try:
        resolve_github_token()
        report.checks.append(
            DoctorCheck(
                name="GitHub Auth",
                ok=True,
                summary="GitHub token available (env or `gh auth token`).",
            )
        )
    except GitHubBuilderError as exc:
        report.checks.append(
            DoctorCheck(
                name="GitHub Auth",
                ok=False,
                summary=str(exc),
                fix_hint="Install GitHub CLI and run `gh auth login`, or set `GITHUB_TOKEN` env var.",
            )
        )

    month = current_month_key()
    _, gh_billed = get_monthly_local_usage("github", month_key=month)
    report.checks.append(
        DoctorCheck(
            name="GitHub CI Budget Safety",
            ok=True,
            optional=True,
            summary=f"Tracked GitHub billed usage ({month}): {gh_billed} / 2000 min (10x macOS rate).",
            details=[BUDGET_CAP_GUIDANCE],
        )
    )

    zsign_bin = find_zsign_binary()
    rcodesign_bin = find_rcodesign_binary()
    if zsign_bin:
        report.checks.append(
            DoctorCheck(name="Code Signer (zsign)", ok=True, summary=f"Found `{zsign_bin}`")
        )
    elif rcodesign_bin:
        report.checks.append(
            DoctorCheck(
                name="Code Signer (rcodesign fallback)",
                ok=True,
                summary=f"Found `{rcodesign_bin}` (zsign.exe not installed; using rcodesign).",
            )
        )
    else:
        report.checks.append(
            DoctorCheck(
                name="Code Signer (zsign)",
                ok=False,
                summary="`zsign.exe` not found.",
                fix_hint=(
                    "Place `zsign.exe` in `%LOCALAPPDATA%\\winToIOSFlutter\\bin\\zsign.exe` "
                    "or on PATH (or set `WINTOIOS_ZSIGN_PATH`)."
                ),
            )
        )

    usbmux_ok, usbmux_msg = check_usbmux_service()
    report.checks.append(
        DoctorCheck(
            name="Apple Mobile Device Service / usbmuxd",
            ok=usbmux_ok,
            summary=usbmux_msg,
            fix_hint="" if usbmux_ok else usbmux_msg,
        )
    )

    if not usbmux_ok:
        report.checks.append(
            DoctorCheck(
                name="Connected iOS Devices",
                ok=False,
                summary="Skipped device detection because usbmuxd is unavailable.",
                fix_hint="Fix usbmuxd / Apple Mobile Device Service first, then plug in your iPhone via USB.",
            )
        )
        return report

    bridge = DeviceBridge()
    try:
        devices = bridge.list_devices()
    except DeviceBridgeError as exc:
        report.checks.append(
            DoctorCheck(
                name="Connected iOS Devices",
                ok=False,
                summary=str(exc),
                fix_hint="Connect an iPhone/iPad via USB, unlock it, and tap 'Trust This Computer'.",
            )
        )
        return report

    report.devices = devices
    if not devices:
        report.checks.append(
            DoctorCheck(
                name="Connected iOS Devices",
                ok=False,
                summary="No USB iOS devices detected.",
                fix_hint=(
                    "Connect your iPhone/iPad using a data-capable USB cable, unlock the screen, "
                    "and tap 'Trust This Computer' if prompted."
                ),
            )
        )
        return report

    for dev in devices:
        tunnel_note = (
            "iOS 17+ detected (uses automatic userspace RemoteXPC/RSD tunnel via pymobiledevice3)"
            if dev.requires_tunnel
            else f"iOS {dev.ios_version} (direct lockdown DDI transport)"
        )
        report.checks.append(
            DoctorCheck(
                name=f"Device: {dev.name}",
                ok=True,
                summary=f"UDID={dev.udid} | {dev.product_type} | iOS {dev.ios_version}",
                details=[tunnel_note],
            )
        )

        if dev.developer_mode_enabled is False:
            report.checks.append(
                DoctorCheck(
                    name=f"Developer Mode ({dev.name})",
                    ok=False,
                    summary="Developer Mode is DISABLED on this iOS device.",
                    fix_hint=(
                        "On your iPhone: Settings > Privacy & Security > Developer Mode -> ON "
                        "(or run `pymobiledevice3 amfi enable-developer-mode`), then reboot and confirm."
                    ),
                )
            )
        elif dev.developer_mode_enabled is True:
            report.checks.append(
                DoctorCheck(
                    name=f"Developer Mode ({dev.name})",
                    ok=True,
                    summary="Enabled",
                )
            )
        else:
            report.checks.append(
                DoctorCheck(
                    name=f"Developer Mode ({dev.name})",
                    ok=True,
                    optional=True,
                    summary="Status unavailable (device may be < iOS 16 or locked).",
                )
            )

        if auto_mount_ddi:
            try:
                bridge.ensure_ddi_mounted(dev.udid)
                dev.ddi_mounted = True
                report.checks.append(
                    DoctorCheck(
                        name=f"Developer Disk Image ({dev.name})",
                        ok=True,
                        summary="Mounted (`mounter auto-mount`).",
                    )
                )
            except DeviceBridgeError as exc:
                dev.ddi_mounted = False
                report.checks.append(
                    DoctorCheck(
                        name=f"Developer Disk Image ({dev.name})",
                        ok=False,
                        summary=f"Failed to mount DDI: {exc}",
                        fix_hint=(
                            "Ensure device is unlocked, Developer Mode is enabled, and you have internet "
                            "access (iOS 17+ DDI personalization requires Apple signing). "
                            "Retry: `pymobiledevice3 mounter auto-mount`"
                        ),
                    )
                )

    return report
