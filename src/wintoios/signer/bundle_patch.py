"""Local Windows `flutter build bundle` patching into cached unsigned IPAs (0 CI minutes)."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path

# Engine snapshot files generated on macOS for the target iOS engine version; preserve if present.
_PRESERVED_ENGINE_SNAPSHOTS = {
    "vm_snapshot_data",
    "isolate_snapshot_data",
    "vm_snapshot_instr",
    "isolate_snapshot_instr",
}


class BundlePatchError(RuntimeError):
    """Raised when local Dart/asset bundle compilation or IPA patching fails."""


def build_local_flutter_bundle(project_root: Path, output_dir: Path | None = None) -> Path:
    """Run `flutter build bundle` locally on Windows to produce updated `kernel_blob.bin` & assets."""
    flutter_exe = shutil.which("flutter") or "flutter"
    target_dir = output_dir or (project_root / "build" / "flutter_assets")
    cmd = [flutter_exe, "build", "bundle", f"--asset-dir={target_dir}"]
    proc = subprocess.run(
        cmd,
        cwd=str(project_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        raise BundlePatchError(f"`flutter build bundle` failed: {detail}")
    if not (target_dir / "kernel_blob.bin").is_file():
        raise BundlePatchError(
            f"`flutter build bundle` finished, but `kernel_blob.bin` was not found in {target_dir}."
        )
    return target_dir


def patch_ipa_flutter_assets(
    *,
    unsigned_ipa: Path,
    flutter_assets_dir: Path,
    output_ipa: Path | None = None,
) -> Path:
    """Replace `App.framework/flutter_assets` inside `unsigned_ipa` with local Windows bundle.

    Preserves macOS-built `vm_snapshot_data` / `isolate_snapshot_data` inside the IPA
    while updating `kernel_blob.bin`, manifests, fonts, and bundled assets in ~1-2 seconds.
    """
    if not unsigned_ipa.is_file():
        raise BundlePatchError(f"Unsigned IPA not found: {unsigned_ipa}")
    if not (flutter_assets_dir / "kernel_blob.bin").is_file():
        raise BundlePatchError(f"Missing `kernel_blob.bin` in {flutter_assets_dir}")

    dest_ipa = output_ipa or unsigned_ipa
    with zipfile.ZipFile(unsigned_ipa, "r") as zin:
        names = zin.namelist()
        assets_prefix: str | None = None
        for entry in names:
            marker = "/Frameworks/App.framework/flutter_assets/"
            idx = entry.find(marker)
            if idx != -1:
                assets_prefix = entry[: idx + len(marker)]
                break

        if assets_prefix is None:
            raise BundlePatchError(
                f"Could not find `Frameworks/App.framework/flutter_assets/` inside {unsigned_ipa.name}. "
                "Run a full `--rebuild` first."
            )

        with tempfile.NamedTemporaryFile(
            prefix="wintoios_patched_", suffix=".ipa", dir=str(dest_ipa.parent), delete=False
        ) as tmp_fh:
            temp_out = Path(tmp_fh.name)

        try:
            with zipfile.ZipFile(temp_out, "w", compression=zipfile.ZIP_DEFLATED) as zout:
                for item in zin.infolist():
                    if item.filename.startswith(assets_prefix):
                        rel = item.filename[len(assets_prefix) :]
                        if rel in _PRESERVED_ENGINE_SNAPSHOTS:
                            zout.writestr(item, zin.read(item.filename))
                        continue
                    zout.writestr(item, zin.read(item.filename))

                for asset_file in sorted(flutter_assets_dir.rglob("*")):
                    if not asset_file.is_file():
                        continue
                    rel_posix = asset_file.relative_to(flutter_assets_dir).as_posix()
                    if rel_posix in _PRESERVED_ENGINE_SNAPSHOTS:
                        continue
                    zout.write(asset_file, f"{assets_prefix}{rel_posix}")

            shutil.move(str(temp_out), str(dest_ipa))
        except Exception:
            if temp_out.exists():
                temp_out.unlink()
            raise

    return dest_ipa
