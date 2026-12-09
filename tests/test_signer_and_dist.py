"""Unit tests for `dist/` cleanup, `.mobileprovision` parsing, and `zsign` invocation."""

from __future__ import annotations

import os
import plistlib
import subprocess
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from wintoios.signer.mobileprovision import parse_mobileprovision
from wintoios.signer.zsign import (
    SignerError,
    canonical_signed_ipa_path,
    clean_dist_directory,
    find_latest_unsigned_ipa,
    inspect_ipa,
    sign_ipa,
)


def _create_dummy_ipa(
    path: Path,
    *,
    bundle_id: str = "com.example.app",
    executable: str = "Runner",
    extensions: tuple[str, ...] = (),
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    info = {
        "CFBundleIdentifier": bundle_id,
        "CFBundleExecutable": executable,
        "CFBundleName": executable,
    }
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("Payload/Runner.app/Info.plist", plistlib.dumps(info))
        zf.writestr(f"Payload/Runner.app/{executable}", b"\xca\xfe\xba\xbe")
        for ext in extensions:
            zf.writestr(
                f"Payload/Runner.app/PlugIns/{ext}/Info.plist",
                plistlib.dumps({"CFBundleIdentifier": f"{bundle_id}.{ext[:-6]}"}),
            )
    return path


def _write_profile(
    path: Path,
    *,
    team_id: str = "TEAM123",
    bundle_id: str = "com.example.app",
    udids: list[str] | None = None,
    days_valid: int = 7,
) -> Path:
    now = datetime.now(timezone.utc)
    data = {
        "UUID": "aaaa-bbbb",
        "Name": "Test Profile",
        "TeamIdentifier": [team_id],
        "TeamName": "Team",
        "ProvisionedDevices": udids if udids is not None else ["UDID-1"],
        "CreationDate": now - timedelta(hours=1),
        "ExpirationDate": now + timedelta(days=days_valid),
        "Entitlements": {
            "application-identifier": f"{team_id}.{bundle_id}",
            "com.apple.developer.team-identifier": team_id,
            "get-task-allow": True,
        },
    }
    path.write_bytes(b"PKCS7_PREFIX" + plistlib.dumps(data, fmt=plistlib.FMT_XML) + b"PKCS7_SUFFIX")
    return path


def test_canonical_signed_ipa_path_prevents_double_signed(tmp_path: Path) -> None:
    assert canonical_signed_ipa_path(tmp_path / "MyApp-unsigned.ipa").name == "MyApp-signed.ipa"
    assert canonical_signed_ipa_path(tmp_path / "MyApp-signed.ipa").name == "MyApp-signed.ipa"
    assert canonical_signed_ipa_path(tmp_path / "MyApp-signed-signed.ipa").name == "MyApp-signed.ipa"
    assert canonical_signed_ipa_path(tmp_path / "MyApp.ipa").name == "MyApp-signed.ipa"


def test_clean_dist_directory_modes(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    dist.mkdir()
    old_unsigned = dist / "App-unsigned.ipa"
    old_signed = dist / "App-signed.ipa"
    bad_double = dist / "App-signed-signed.ipa"
    for f in (old_unsigned, old_signed, bad_double):
        f.write_bytes(b"zip")

    removed_install = clean_dist_directory(dist, mode="install", keep_ipa=old_unsigned)
    assert {p.name for p in removed_install} == {"App-signed.ipa", "App-signed-signed.ipa"}
    assert old_unsigned.exists()

    old_signed.write_bytes(b"zip")
    removed_rebuild = clean_dist_directory(dist, mode="rebuild")
    assert {p.name for p in removed_rebuild} == {"App-unsigned.ipa", "App-signed.ipa"}
    assert list(dist.glob("*.ipa")) == []


def test_find_latest_unsigned_ipa(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    dist.mkdir()
    older = dist / "Old-unsigned.ipa"
    newer = dist / "New-unsigned.ipa"
    signed = dist / "New-signed.ipa"
    older.write_bytes(b"1")
    newer.write_bytes(b"2")
    signed.write_bytes(b"3")
    now = time.time()
    os.utime(older, (now - 100, now - 100))
    os.utime(newer, (now - 10, now - 10))
    os.utime(signed, (now, now))

    assert find_latest_unsigned_ipa(dist) == newer


def test_parse_mobileprovision_and_matching(tmp_path: Path) -> None:
    prof_path = _write_profile(tmp_path / "dev.mobileprovision", bundle_id="com.wto.abc.*", udids=["UDID-A"])
    info = parse_mobileprovision(prof_path)
    assert info.team_id == "TEAM123"
    assert info.matches_bundle_id("com.wto.abc.myapp") is True
    assert info.matches_bundle_id("com.other.app") is False
    assert info.allows_device("UDID-A") is True
    assert info.allows_device("UDID-B") is False
    assert info.is_expired() is False


def test_sign_ipa_invokes_zsign_with_bundle_rewrite_and_strips_appex(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dist = tmp_path / "dist"
    unsigned = _create_dummy_ipa(
        dist / "Demo-unsigned.ipa",
        bundle_id="com.example.demo",
        extensions=("WidgetExtension.appex",),
    )
    prof = _write_profile(tmp_path / "dev.mobileprovision", bundle_id="com.wto.free.demo", udids=["UDID-1"])
    p12 = tmp_path / "dev.p12"
    p12.write_bytes(b"dummy-p12")
    fake_zsign = tmp_path / "zsign.exe"
    fake_zsign.write_bytes(b"exe")

    captured_cmds: list[list[str]] = []
    inspected_input_entries: list[str] = []

    def fake_run(cmd: list[str], capture_output: bool, text: bool, check: bool) -> subprocess.CompletedProcess[str]:
        captured_cmds.append(cmd)
        out_idx = cmd.index("-o") + 1
        out_path = Path(cmd[out_idx])
        in_path = Path(cmd[-1])
        with zipfile.ZipFile(in_path, "r") as zf:
            inspected_input_entries.extend(zf.namelist())
        out_path.write_bytes(b"SIGNED_IPA")
        return subprocess.CompletedProcess(cmd, 0, stdout="Signed OK", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    result = sign_ipa(
        unsigned_ipa=unsigned,
        mobileprovision_path=prof,
        output_dir=dist,
        p12_path=p12,
        p12_password="secret",
        target_bundle_id="com.wto.free.demo",
        target_udid="UDID-1",
        is_free_account=True,
        strip_extensions=True,
        zsign_bin=fake_zsign,
    )

    assert result.signed_ipa_path == dist / "Demo-signed.ipa"
    assert result.effective_bundle_id == "com.wto.free.demo"
    assert result.stripped_extensions == ["WidgetExtension.appex"]
    assert any("WidgetExtension.appex" in w for w in result.warnings)
    assert not any("PlugIns/" in name for name in inspected_input_entries)

    cmd = captured_cmds[0]
    assert str(fake_zsign) == cmd[0]
    assert "-k" in cmd and str(p12) in cmd
    assert "-p" in cmd and "secret" in cmd
    assert "-m" in cmd and str(prof) in cmd
    assert "-b" in cmd and "com.wto.free.demo" in cmd


def test_sign_ipa_rejects_expired_or_unprovisioned_device(tmp_path: Path) -> None:
    unsigned = _create_dummy_ipa(tmp_path / "App-unsigned.ipa")
    expired_prof = _write_profile(tmp_path / "expired.mobileprovision", days_valid=-1)
    p12 = tmp_path / "dev.p12"
    p12.write_bytes(b"p12")

    with pytest.raises(SignerError, match="expired"):
        sign_ipa(
            unsigned_ipa=unsigned,
            mobileprovision_path=expired_prof,
            p12_path=p12,
            zsign_bin=tmp_path / "zsign.exe",
        )

    valid_prof = _write_profile(tmp_path / "valid.mobileprovision", udids=["OTHER-UDID"], days_valid=7)
    with pytest.raises(SignerError, match="NOT provisioned"):
        sign_ipa(
            unsigned_ipa=unsigned,
            mobileprovision_path=valid_prof,
            p12_path=p12,
            target_udid="MY-UDID",
            zsign_bin=tmp_path / "zsign.exe",
        )

    info = inspect_ipa(unsigned)
    assert info.bundle_id == "com.example.app"
    assert info.executable_name == "Runner"


def test_patch_ipa_flutter_assets_updates_kernel_and_preserves_engine_snapshots(tmp_path: Path) -> None:
    from wintoios.signer.bundle_patch import patch_ipa_flutter_assets

    ipa = tmp_path / "App-unsigned.ipa"
    with zipfile.ZipFile(ipa, "w") as zf:
        zf.writestr("Payload/Runner.app/Info.plist", b"<plist/>")
        zf.writestr("Payload/Runner.app/Frameworks/App.framework/flutter_assets/kernel_blob.bin", b"OLD_DART")
        zf.writestr("Payload/Runner.app/Frameworks/App.framework/flutter_assets/vm_snapshot_data", b"MAC_VM_SNAP")
        zf.writestr("Payload/Runner.app/Frameworks/App.framework/flutter_assets/isolate_snapshot_data", b"MAC_ISO_SNAP")
        zf.writestr("Payload/Runner.app/Frameworks/App.framework/flutter_assets/assets/old.png", b"OLD_PNG")

    local_assets = tmp_path / "flutter_assets"
    (local_assets / "assets").mkdir(parents=True)
    (local_assets / "kernel_blob.bin").write_bytes(b"NEW_DART_FROM_WIN")
    (local_assets / "vm_snapshot_data").write_bytes(b"WIN_VM_SHOULD_NOT_OVERWRITE")
    (local_assets / "assets" / "new.png").write_bytes(b"NEW_PNG")

    patch_ipa_flutter_assets(unsigned_ipa=ipa, flutter_assets_dir=local_assets)

    with zipfile.ZipFile(ipa, "r") as zf:
        names = set(zf.namelist())
        assert "Payload/Runner.app/Info.plist" in names
        assert zf.read("Payload/Runner.app/Frameworks/App.framework/flutter_assets/kernel_blob.bin") == b"NEW_DART_FROM_WIN"
        assert zf.read("Payload/Runner.app/Frameworks/App.framework/flutter_assets/vm_snapshot_data") == b"MAC_VM_SNAP"
        assert zf.read("Payload/Runner.app/Frameworks/App.framework/flutter_assets/isolate_snapshot_data") == b"MAC_ISO_SNAP"
        assert zf.read("Payload/Runner.app/Frameworks/App.framework/flutter_assets/assets/new.png") == b"NEW_PNG"
        assert "Payload/Runner.app/Frameworks/App.framework/flutter_assets/assets/old.png" not in names
