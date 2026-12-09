"""Unit tests for Dart VM Service URI regex parsing, trust retry, and custom-device config."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from wintoios.device_bridge.models import IOSDevice
from wintoios.flutter_attach.attach import AttachError, launch_and_wait_for_vm_service
from wintoios.flutter_attach.custom_device import (
    register_custom_device,
    unregister_custom_device,
)
from wintoios.flutter_attach.vm_service import (
    detect_untrusted_developer_hint,
    parse_vm_service_uri,
)


@pytest.mark.parametrize(
    ("line", "expected_port", "expected_token"),
    [
        (
            "flutter: The Dart VM service is listening on http://127.0.0.1:54321/aB3_dE-=/",
            54321,
            "aB3_dE-=",
        ),
        (
            "Dec  9 10:15:02 iPhone Runner(Flutter)[412] <Notice>: "
            "flutter: The Dart VM service is listening on https://127.0.0.1:49888/xyzToken123=/",
            49888,
            "xyzToken123=",
        ),
        (
            "\x1b[32mObservatory listening on http://127.0.0.1:8123/tok_99/\x1b[0m",
            8123,
            "tok_99",
        ),
        (
            "flutter: The Dart VM service is listening on http://127.0.0.1:61001/",
            61001,
            "",
        ),
    ],
)
def test_parse_vm_service_uri(line: str, expected_port: int, expected_token: str) -> None:
    match = parse_vm_service_uri(line)
    assert match is not None
    assert match.device_port == expected_port
    assert match.auth_token == expected_token
    local_uri = match.build_local_debug_uri(45000)
    if expected_token:
        assert local_uri == f"http://127.0.0.1:45000/{expected_token}/"
    else:
        assert local_uri == "http://127.0.0.1:45000/"


def test_parse_vm_service_uri_ignores_unrelated_logs() -> None:
    assert parse_vm_service_uri("Runner: App launched normally") is None
    assert parse_vm_service_uri("http://192.168.1.10:8080/api") is None


def test_detect_untrusted_developer_hint() -> None:
    assert detect_untrusted_developer_hint("Developer App Certificate not trusted (0xe8008015)") is True
    assert detect_untrusted_developer_hint("Untrusted developer profile") is True
    assert detect_untrusted_developer_hint("flutter: Hello World") is False


class _FakePopen:
    def __init__(self, lines: list[str]) -> None:
        self.stdout = iter(lines)
        self._terminated = False

    def poll(self) -> int | None:
        return 0 if self._terminated else None

    def terminate(self) -> None:
        self._terminated = True

    def wait(self, timeout: float | None = None) -> int:
        return 0

    def kill(self) -> None:
        self._terminated = True


class _FakeBridge:
    def __init__(self, log_batches: list[list[str]]) -> None:
        self._batches = list(log_batches)
        self.launch_calls = 0

    def start_log_stream(self, udid: str, process_name: str | None = None, **_: object) -> _FakePopen:
        lines = self._batches.pop(0) if self._batches else []
        return _FakePopen(lines)

    def launch_app(self, udid: str, bundle_id: str, **_: object) -> int:
        self.launch_calls += 1
        return 100 + self.launch_calls


def test_first_launch_untrusted_retries_once_without_reinstall() -> None:
    bridge = _FakeBridge(
        [
            ["amfid: Developer App Certificate has not been explicitly trusted (0xe8008015)\n"],
            ["flutter: The Dart VM service is listening on http://127.0.0.1:51234/retryOK=/\n"],
        ]
    )
    prompts: list[str] = []

    match = launch_and_wait_for_vm_service(
        bridge=bridge,  # type: ignore[arg-type]
        udid="UDID-1",
        bundle_id="com.example.app",
        is_first_launch_after_install=True,
        startup_timeout=2.0,
        on_trust_prompt=prompts.append,
    )

    assert bridge.launch_calls == 2
    assert len(prompts) == 1
    assert "Settings > General > VPN & Device Management" in prompts[0]
    assert match.device_port == 51234
    assert match.auth_token == "retryOK="


def test_fast_launch_timeout_does_not_retry() -> None:
    bridge = _FakeBridge([["Runner started\n"]])
    with pytest.raises(AttachError, match="Timed out"):
        launch_and_wait_for_vm_service(
            bridge=bridge,  # type: ignore[arg-type]
            udid="UDID-1",
            bundle_id="com.example.app",
            is_first_launch_after_install=False,
            startup_timeout=0.3,
        )
    assert bridge.launch_calls == 1


def test_custom_device_register_and_unregister(tmp_path: Path) -> None:
    cfg_path = tmp_path / ".flutter_custom_devices.json"
    cfg_path.write_text(
        json.dumps({"custom-devices": [{"id": "existing-pi", "label": "Pi"}]}),
        encoding="utf-8",
    )

    path, ok, _ = register_custom_device(
        device_id="wintoios-iphone",
        label="Nihal iPhone",
        ios_version="18.1",
        udid="UDID-XYZ",
        config_path=cfg_path,
        run_flutter_enable=False,
    )
    assert ok is True
    data = json.loads(path.read_text(encoding="utf-8"))
    ids = [d["id"] for d in data["custom-devices"]]
    assert ids == ["existing-pi", "wintoios-iphone"]

    entry = data["custom-devices"][1]
    assert entry["platform"] in (None, "linux-arm64", "linux-x64")
    assert entry["pingSuccessRegex"] == "WINTOIOS_DEVICE_ONLINE"
    assert entry["forwardPortSuccessRegex"] == "WINTOIOS_FORWARD_READY"

    _, removed = unregister_custom_device(device_id="wintoios-iphone", config_path=cfg_path)
    assert removed is True
    after = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert [d["id"] for d in after["custom-devices"]] == ["existing-pi"]


def test_ios_device_tunnel_flag() -> None:
    assert IOSDevice("u1", "iPhone", "iPhone16,1", "17.4.1").requires_tunnel is True
    assert IOSDevice("u2", "iPhone", "iPhone14,2", "16.6").requires_tunnel is False


def test_device_bridge_list_devices_async_and_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    import types
    import sys
    from wintoios.device_bridge.bridge import DeviceBridge

    class _FakeMuxDev:
        def __init__(self, serial: str, connection_type: str) -> None:
            self.serial = serial
            self.connection_type = connection_type

    class _FakeLockdown:
        async def get_value(self, key: str):
            return {"DeviceName": "My iPhone", "ProductType": "iPhone15,2", "ProductVersion": "17.6"}[key]

        async def get_developer_mode_status(self) -> bool:
            return True

        async def __aexit__(self, *args):
            return None

    async def fake_list_devices():
        return [_FakeMuxDev("USB-UDID", "USB"), _FakeMuxDev("WIFI-UDID", "Network")]

    async def fake_create_using_usbmux(serial: str, connection_type: str):
        assert serial == "USB-UDID"
        return _FakeLockdown()

    fake_usbmux = types.SimpleNamespace(list_devices=fake_list_devices)
    fake_lockdown = types.SimpleNamespace(create_using_usbmux=fake_create_using_usbmux)
    fake_pmd3 = types.SimpleNamespace(usbmux=fake_usbmux, lockdown=fake_lockdown)

    monkeypatch.setitem(sys.modules, "pymobiledevice3", fake_pmd3)
    monkeypatch.setitem(sys.modules, "pymobiledevice3.usbmux", fake_usbmux)
    monkeypatch.setitem(sys.modules, "pymobiledevice3.lockdown", fake_lockdown)

    devices = DeviceBridge().list_devices(usb_only=True)
    assert len(devices) == 1
    assert devices[0].udid == "USB-UDID"
    assert devices[0].name == "My iPhone"
    assert devices[0].requires_tunnel is True
    assert devices[0].developer_mode_enabled is True
