"""Wrapper around `pymobiledevice3` for DDI mounting, IPA install, DVT launch, logs, and USB forwarding."""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from wintoios.device_bridge.models import IOSDevice


async def _maybe_await(value: Any) -> Any:
    """Await `value` if it is awaitable, supporting both sync and async pymobiledevice3 APIs."""
    if inspect.isawaitable(value):
        return await value
    return value


def run_coro_sync(coro: Any) -> Any:
    """Run an async coroutine safely from synchronous code (even if a loop exists)."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    result: list[Any] = []
    err: list[BaseException] = []
    import threading

    def runner() -> None:
        try:
            result.append(asyncio.run(coro))
        except BaseException as exc:
            err.append(exc)

    t = threading.Thread(target=runner, daemon=True)
    t.start()
    t.join()
    if err:
        raise err[0]
    return result[0] if result else None


class DeviceBridgeError(RuntimeError):
    """Raised when a device operation via `pymobiledevice3` fails."""


def pymobiledevice3_cmd(*args: str) -> list[str]:
    """Return command list to execute `pymobiledevice3` reliably inside the active Python env."""
    if getattr(sys, "frozen", False):
        return ["pymobiledevice3", "--no-color", *args]
    return [sys.executable, "-m", "pymobiledevice3", "--no-color", *args]


def find_free_local_port() -> int:
    """Bind an ephemeral socket on `127.0.0.1` and return an available Windows TCP port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def is_local_port_open(port: int, host: str = "127.0.0.1", timeout: float = 0.25) -> bool:
    """Check whether `host:port` is accepting TCP connections."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        try:
            sock.connect((host, port))
            return True
        except OSError:
            return False


class PortForwarder:
    """Context manager running `pymobiledevice3 usbmux forward` over USB."""

    def __init__(
        self,
        *,
        udid: str | None,
        host_port: int,
        device_port: int,
        host: str = "127.0.0.1",
    ) -> None:
        self.udid = udid
        self.host_port = host_port
        self.device_port = device_port
        self.host = host
        self._proc: subprocess.Popen[str] | None = None

    def start(self, ready_timeout: float = 8.0) -> None:
        args = ["usbmux", "forward", "--host", self.host]
        if self.udid:
            args.extend(["--serial", self.udid])
        args.extend([str(self.host_port), str(self.device_port)])

        self._proc = subprocess.Popen(
            pymobiledevice3_cmd(*args),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

        deadline = time.monotonic() + ready_timeout
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                output = self._proc.stdout.read() if self._proc.stdout else ""
                raise DeviceBridgeError(
                    f"USB port forward ({self.host_port} -> {self.device_port}) exited early: {output.strip()}"
                )
            if is_local_port_open(self.host_port, self.host):
                return
            time.sleep(0.15)

        # Process still running; assume forwarder socket initialization finished or is lazy
        if self._proc.poll() is not None:
            raise DeviceBridgeError("USB port forwarder failed to stay active.")

    def stop(self) -> None:
        if self._proc is None:
            return
        if self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                self._proc.kill()
        self._proc = None

    def __enter__(self) -> PortForwarder:
        self.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.stop()


class DeviceBridge:
    """High-level interface to `pymobiledevice3` device services."""

    @staticmethod
    def _run(args: list[str], *, timeout: float | None = None) -> subprocess.CompletedProcess[str]:
        proc = subprocess.run(
            pymobiledevice3_cmd(*args),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        return proc

    def list_devices(self, *, usb_only: bool = True) -> list[IOSDevice]:
        """List connected iOS devices via `pymobiledevice3.usbmux` (with CLI JSON fallback)."""
        devices: list[IOSDevice] = []
        try:
            from pymobiledevice3 import usbmux
            from pymobiledevice3.lockdown import create_using_usbmux

            async def _query_all() -> list[IOSDevice]:
                found: list[IOSDevice] = []
                raw_devs = await _maybe_await(usbmux.list_devices())
                for mux_dev in raw_devs:
                    conn_type = str(getattr(mux_dev, "connection_type", "USB"))
                    if usb_only and conn_type.upper() != "USB":
                        continue
                    udid = str(mux_dev.serial)
                    name = "iPhone"
                    product_type = "iPhone"
                    ios_version = "0.0"
                    dev_mode: bool | None = None
                    try:
                        lockdown = await _maybe_await(
                            create_using_usbmux(serial=udid, connection_type=conn_type)
                        )
                        try:
                            name = str((await _maybe_await(lockdown.get_value(key="DeviceName"))) or name)
                            product_type = str(
                                (await _maybe_await(lockdown.get_value(key="ProductType"))) or product_type
                            )
                            ios_version = str(
                                (await _maybe_await(lockdown.get_value(key="ProductVersion")))
                                or ios_version
                            )
                            try:
                                dev_mode = bool(
                                    await _maybe_await(lockdown.get_developer_mode_status())
                                )
                            except Exception:
                                dev_mode = None
                        finally:
                            if hasattr(lockdown, "__aexit__"):
                                await lockdown.__aexit__(None, None, None)
                            elif hasattr(lockdown, "close"):
                                await _maybe_await(lockdown.close())
                    except Exception:
                        pass
                    found.append(
                        IOSDevice(
                            udid=udid,
                            name=name,
                            product_type=product_type,
                            ios_version=ios_version,
                            connection_type=conn_type,
                            developer_mode_enabled=dev_mode,
                        )
                    )
                return found

            return run_coro_sync(_query_all())
        except ImportError:
            pass
        except Exception as exc:
            raise DeviceBridgeError(f"Failed querying usbmux devices: {exc}") from exc

        # Subprocess JSON fallback
        cli_args = ["usbmux", "list"] + (["--usb"] if usb_only else [])
        proc = self._run(cli_args, timeout=15.0)
        if proc.returncode != 0:
            raise DeviceBridgeError(proc.stderr.strip() or proc.stdout.strip() or "usbmux list failed")
        try:
            items: list[dict[str, Any]] = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise DeviceBridgeError(f"Could not parse `pymobiledevice3 usbmux list`: {exc}") from exc
        for item in items:
            devices.append(
                IOSDevice(
                    udid=str(item.get("UniqueDeviceID") or item.get("Identifier") or ""),
                    name=str(item.get("DeviceName") or "iPhone"),
                    product_type=str(item.get("ProductType") or "iPhone"),
                    ios_version=str(item.get("ProductVersion") or "0.0"),
                    connection_type=str(item.get("ConnectionType") or "USB"),
                )
            )
        return devices

    def select_device(self, udid: str | None = None) -> IOSDevice:
        """Return matching connected USB device or the first USB device."""
        devices = self.list_devices(usb_only=True)
        if not devices:
            raise DeviceBridgeError(
                "No USB-connected iPhone/iPad found. Connect your device, unlock it, and tap Trust."
            )
        if udid:
            for dev in devices:
                if dev.udid.lower() == udid.strip().lower():
                    return dev
            raise DeviceBridgeError(f"Connected iOS device with UDID `{udid}` not found.")
        return devices[0]

    def ensure_ddi_mounted(self, udid: str) -> None:
        """Mount Developer Disk Image (DDI) using `pymobiledevice3 mounter auto-mount`."""
        proc = self._run(["mounter", "auto-mount", "--udid", udid], timeout=120.0)
        if proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            raise DeviceBridgeError(f"DDI auto-mount failed for {udid}: {detail}")

    def is_app_installed(self, udid: str, bundle_id: str) -> bool:
        """Return True if `bundle_id` is currently installed on `udid`."""
        if not bundle_id:
            return False
        proc = self._run(["apps", "query", "--udid", udid, bundle_id], timeout=20.0)
        if proc.returncode != 0:
            return False
        try:
            data = json.loads(proc.stdout)
        except json.JSONDecodeError:
            return bundle_id in (proc.stdout or "")
        if isinstance(data, dict):
            return bool(data.get(bundle_id))
        return False

    def install_ipa(self, udid: str, ipa_path: Path) -> None:
        """Install signed `.ipa` onto the connected device."""
        if not ipa_path.is_file():
            raise DeviceBridgeError(f"IPA file does not exist: {ipa_path}")
        proc = self._run(
            ["apps", "install", "--developer", "--udid", udid, str(ipa_path)],
            timeout=300.0,
        )
        if proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            raise DeviceBridgeError(f"App installation failed: {detail}")

    def launch_app(
        self,
        udid: str,
        bundle_id: str,
        *,
        kill_existing: bool = True,
        tunnel: str | None = None,
    ) -> int | None:
        """Launch installed app via `pymobiledevice3 developer dvt launch` and return PID if known."""
        args = ["developer", "dvt", "launch", "--udid", udid]
        args.append("--kill-existing" if kill_existing else "--no-kill-existing")
        if tunnel:
            args.extend(["--tunnel", tunnel])
        args.append(bundle_id)

        proc = self._run(args, timeout=45.0)
        combined = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        if proc.returncode != 0:
            raise DeviceBridgeError(f"DVT launch failed for `{bundle_id}`: {combined}")

        match = re.search(r"(?:pid|Process launched with pid)\s*[:=]?\s*(\d+)", combined, re.I)
        if match:
            return int(match.group(1))
        plain_int = re.search(r"^\s*(\d+)\s*$", combined, re.M)
        return int(plain_int.group(1)) if plain_int else None

    def start_log_stream(
        self,
        udid: str,
        process_name: str | None = None,
        *,
        use_oslog: bool = False,
        pid: int | None = None,
    ) -> subprocess.Popen[str]:
        """Start streaming live device logs (`syslog live` or `developer dvt oslog`)."""
        if use_oslog:
            args = ["developer", "dvt", "oslog", "--udid", udid, "--format", "text"]
            if pid is not None:
                args.extend(["--pid", str(pid)])
        else:
            args = ["syslog", "live", "--udid", udid, "--format", "text"]
            if process_name:
                args.extend(["--process-name", process_name])

        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        return subprocess.Popen(
            pymobiledevice3_cmd(*args),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
        )

    def take_screenshot(self, udid: str, out_path: Path) -> Path:
        """Capture PNG screenshot using DVT (`developer dvt screenshot`)."""
        proc = self._run(
            ["developer", "dvt", "screenshot", "--udid", udid, str(out_path)],
            timeout=30.0,
        )
        if proc.returncode != 0 or not out_path.is_file():
            detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            raise DeviceBridgeError(f"Screenshot failed: {detail}")
        return out_path
