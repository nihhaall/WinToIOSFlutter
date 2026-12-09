"""IPA inspection, `dist/` hygiene, and `zsign` (with optional `rcodesign`) code signing."""

from __future__ import annotations

import os
import plistlib
import re
import shutil
import subprocess
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from wintoios.config import get_bin_dir
from wintoios.signer.mobileprovision import parse_mobileprovision


class SignerError(RuntimeError):
    """Raised when IPA inspection or signing fails."""


@dataclass(slots=True)
class IpaInspection:
    ipa_path: Path
    app_dir_name: str
    bundle_id: str
    executable_name: str
    display_name: str
    app_extensions: list[str] = field(default_factory=list)
    watch_apps: list[str] = field(default_factory=list)


@dataclass(slots=True)
class SignResult:
    signed_ipa_path: Path
    effective_bundle_id: str
    executable_name: str
    signer_tool: str
    stripped_extensions: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def canonical_app_slug(ipa_path: Path) -> str:
    """Strip any `-unsigned` / `-signed` suffixes so names never stack into `*-signed-signed`."""
    stem = ipa_path.stem
    cleaned = re.sub(r"(?:-(?:unsigned|signed))+$", "", stem, flags=re.IGNORECASE)
    return cleaned or "Runner"


def canonical_signed_ipa_path(unsigned_ipa: Path, dist_dir: Path | None = None) -> Path:
    """Return canonical `<app>-signed.ipa` path inside `dist_dir` (never `*-signed-signed.ipa`)."""
    target_dir = dist_dir or unsigned_ipa.parent
    slug = canonical_app_slug(unsigned_ipa)
    return target_dir / f"{slug}-signed.ipa"


def clean_dist_directory(
    dist_dir: Path,
    *,
    mode: str = "rebuild",
    keep_ipa: Path | None = None,
) -> list[Path]:
    """Remove stale `.ipa` files from `dist/`.

    - `mode="rebuild"`: deletes ALL existing `.ipa` files (except `keep_ipa` if given)
      before downloading a fresh build.
    - `mode="install"`: deletes stale `*-signed*.ipa` files while keeping `keep_ipa`
      (or the latest unsigned IPA).
    """
    if not dist_dir.is_dir():
        return []

    removed: list[Path] = []
    keep_resolved = keep_ipa.resolve() if keep_ipa else None

    for candidate in sorted(dist_dir.glob("*.ipa")):
        if keep_resolved and candidate.resolve() == keep_resolved:
            continue
        if mode == "rebuild":
            candidate.unlink()
            removed.append(candidate)
        elif mode == "install":
            name_lower = candidate.name.lower()
            if "-signed" in name_lower:
                candidate.unlink()
                removed.append(candidate)
        else:
            raise ValueError(f"Unsupported clean_dist_directory mode: {mode!r}")

    return removed


def find_latest_unsigned_ipa(dist_dir: Path) -> Path | None:
    """Return the newest unsigned `.ipa` file in `dist/`."""
    if not dist_dir.is_dir():
        return None
    unsigned = sorted(
        (p for p in dist_dir.glob("*-unsigned.ipa") if p.is_file()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if unsigned:
        return unsigned[0]

    others = sorted(
        (p for p in dist_dir.glob("*.ipa") if p.is_file() and "-signed" not in p.name.lower()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    return others[0] if others else None


def find_zsign_binary() -> Path | None:
    """Locate `zsign.exe` / `zsign` from env override, bundled `bin/`, cache, or PATH."""
    env_override = os.environ.get("WINTOIOS_ZSIGN_PATH")
    if env_override:
        p = Path(env_override).expanduser()
        if p.is_file():
            return p

    exe_names = ["zsign.exe", "zsign"] if os.name == "nt" else ["zsign", "zsign.exe"]
    pkg_bin = Path(__file__).resolve().parent.parent / "bin"
    cache_bin = get_bin_dir()

    for directory in (pkg_bin, cache_bin):
        for name in exe_names:
            candidate = directory / name
            if candidate.is_file():
                return candidate

    for name in exe_names:
        found = shutil.which(name)
        if found:
            return Path(found)
    return None


def find_rcodesign_binary() -> Path | None:
    """Locate optional `rcodesign` (`apple-codesign`) binary as fallback."""
    env_override = os.environ.get("WINTOIOS_RCODESIGN_PATH")
    if env_override:
        p = Path(env_override).expanduser()
        if p.is_file():
            return p

    exe_names = ["rcodesign.exe", "rcodesign"] if os.name == "nt" else ["rcodesign"]
    cache_bin = get_bin_dir()
    for name in exe_names:
        if (cache_bin / name).is_file():
            return cache_bin / name
        found = shutil.which(name)
        if found:
            return Path(found)
    return None


def inspect_ipa(ipa_path: Path) -> IpaInspection:
    """Read bundle metadata and detect nested `.appex` / Watch extensions in an IPA."""
    if not ipa_path.is_file():
        raise SignerError(f"IPA file not found: {ipa_path}")

    with zipfile.ZipFile(ipa_path, "r") as zf:
        names = zf.namelist()
        app_dirs: set[str] = set()
        extensions: set[str] = set()
        watch_apps: set[str] = set()

        for entry in names:
            parts = entry.split("/")
            if len(parts) >= 2 and parts[0] == "Payload" and parts[1].endswith(".app"):
                app_dirs.add(parts[1])
                if len(parts) >= 4 and parts[2] == "PlugIns" and parts[3].endswith(".appex"):
                    extensions.add(parts[3])
                if len(parts) >= 4 and parts[2] == "Watch" and parts[3].endswith(".app"):
                    watch_apps.add(parts[3])

        if not app_dirs:
            raise SignerError(f"No Payload/*.app bundle found inside {ipa_path}")

        app_dir_name = sorted(app_dirs)[0]
        info_plist_member = f"Payload/{app_dir_name}/Info.plist"
        if info_plist_member not in names:
            raise SignerError(f"Missing {info_plist_member} inside {ipa_path}")

        info = plistlib.loads(zf.read(info_plist_member))
        bundle_id = str(info.get("CFBundleIdentifier") or "")
        executable = str(info.get("CFBundleExecutable") or app_dir_name[:-4])
        display_name = str(
            info.get("CFBundleDisplayName") or info.get("CFBundleName") or executable
        )

    return IpaInspection(
        ipa_path=ipa_path,
        app_dir_name=app_dir_name,
        bundle_id=bundle_id,
        executable_name=executable,
        display_name=display_name,
        app_extensions=sorted(extensions),
        watch_apps=sorted(watch_apps),
    )


def _strip_extensions_to_temp_ipa(src_ipa: Path, dst_ipa: Path, app_dir_name: str) -> None:
    """Copy `src_ipa` to `dst_ipa` excluding `PlugIns/*.appex` and `Watch/*.app`."""
    plugins_prefix = f"Payload/{app_dir_name}/PlugIns/"
    watch_prefix = f"Payload/{app_dir_name}/Watch/"
    with zipfile.ZipFile(src_ipa, "r") as zin, zipfile.ZipFile(
        dst_ipa, "w", compression=zipfile.ZIP_DEFLATED
    ) as zout:
        for item in zin.infolist():
            if item.filename.startswith(plugins_prefix) or item.filename.startswith(watch_prefix):
                continue
            zout.writestr(item, zin.read(item.filename))


def _build_zsign_command(
    *,
    zsign_bin: Path,
    input_ipa: Path,
    output_ipa: Path,
    mobileprovision: Path,
    p12_path: Path | None = None,
    p12_password: str | None = None,
    key_pem_path: Path | None = None,
    cert_pem_path: Path | None = None,
    bundle_id: str | None = None,
    zip_level: int = 6,
) -> list[str]:
    cmd: list[str] = [str(zsign_bin)]
    if p12_path is not None:
        cmd.extend(["-k", str(p12_path)])
        if p12_password:
            cmd.extend(["-p", p12_password])
    elif key_pem_path is not None and cert_pem_path is not None:
        cmd.extend(["-k", str(key_pem_path), "-c", str(cert_pem_path)])
    else:
        raise SignerError("Must provide either `p12_path` or both `key_pem_path` and `cert_pem_path`.")

    cmd.extend(["-m", str(mobileprovision)])
    if bundle_id:
        cmd.extend(["-b", bundle_id])
    cmd.extend(["-z", str(zip_level), "-o", str(output_ipa), str(input_ipa)])
    return cmd


def _sign_with_rcodesign(
    *,
    rcodesign_bin: Path,
    input_ipa: Path,
    output_ipa: Path,
    mobileprovision: Path,
    p12_path: Path,
    p12_password: str | None,
    bundle_id: str | None,
) -> None:
    with tempfile.TemporaryDirectory(prefix="wintoios_rcodesign_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        extract_dir = tmp_path / "extracted"
        with zipfile.ZipFile(input_ipa, "r") as zf:
            zf.extractall(extract_dir)

        payload_dir = extract_dir / "Payload"
        app_bundles = list(payload_dir.glob("*.app"))
        if not app_bundles:
            raise SignerError("No .app bundle inside extracted IPA.")
        app_bundle = app_bundles[0]

        if bundle_id:
            info_path = app_bundle / "Info.plist"
            with info_path.open("rb") as fh:
                info = plistlib.load(fh)
            info["CFBundleIdentifier"] = bundle_id
            with info_path.open("wb") as fh:
                plistlib.dump(info, fh)

        code_sig = app_bundle / "_CodeSignature"
        if code_sig.exists():
            shutil.rmtree(code_sig)

        shutil.copy2(mobileprovision, app_bundle / "embedded.mobileprovision")

        cmd = [str(rcodesign_bin), "sign", "--p12-file", str(p12_path)]
        if p12_password:
            cmd.extend(["--p12-password", p12_password])
        cmd.append(str(app_bundle))

        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise SignerError(
                f"rcodesign failed (exit {proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}"
            )

        with zipfile.ZipFile(output_ipa, "w", compression=zipfile.ZIP_DEFLATED) as zout:
            for file_path in extract_dir.rglob("*"):
                if file_path.is_file():
                    zout.write(file_path, file_path.relative_to(extract_dir).as_posix())


def sign_ipa(
    *,
    unsigned_ipa: Path,
    mobileprovision_path: Path,
    output_dir: Path | None = None,
    p12_path: Path | None = None,
    p12_password: str | None = None,
    key_pem_path: Path | None = None,
    cert_pem_path: Path | None = None,
    target_bundle_id: str | None = None,
    target_udid: str | None = None,
    is_free_account: bool = False,
    strip_extensions: bool = True,
    zsign_bin: Path | None = None,
    rcodesign_bin: Path | None = None,
) -> SignResult:
    """Sign an unsigned `.ipa` locally on Windows using `zsign` (or `rcodesign` fallback)."""
    inspection = inspect_ipa(unsigned_ipa)
    prov_info = parse_mobileprovision(mobileprovision_path)

    if prov_info.is_expired():
        raise SignerError(
            f"Provisioning profile '{prov_info.name}' expired on {prov_info.expiration_date}."
        )
    if target_udid and not prov_info.allows_device(target_udid):
        raise SignerError(
            f"Connected device UDID {target_udid} is NOT provisioned in {mobileprovision_path.name}."
        )

    effective_bundle_id = target_bundle_id or inspection.bundle_id
    if not prov_info.matches_bundle_id(effective_bundle_id):
        if prov_info.bundle_id_pattern and "*" not in prov_info.bundle_id_pattern:
            effective_bundle_id = prov_info.bundle_id_pattern

    dist_dir = output_dir or unsigned_ipa.parent
    dist_dir.mkdir(parents=True, exist_ok=True)
    clean_dist_directory(dist_dir, mode="install", keep_ipa=unsigned_ipa)
    signed_ipa = canonical_signed_ipa_path(unsigned_ipa, dist_dir=dist_dir)

    warnings: list[str] = []
    stripped: list[str] = []
    source_ipa = unsigned_ipa

    has_nested = bool(inspection.app_extensions or inspection.watch_apps)
    if has_nested:
        nested_names = [*inspection.app_extensions, *inspection.watch_apps]
        if is_free_account and strip_extensions:
            warnings.append(
                "Free Apple ID profiles cannot sign nested extensions with custom entitlements; "
                f"stripping: {', '.join(nested_names)}"
            )
            stripped = nested_names
        elif is_free_account:
            warnings.append(
                "IPA contains nested extensions "
                f"({', '.join(nested_names)}). Free Apple IDs usually fail to install extensions "
                "unless stripped (--strip-extensions)."
            )

    resolved_zsign = zsign_bin or find_zsign_binary()
    resolved_rcodesign = rcodesign_bin or find_rcodesign_binary()

    if resolved_zsign is None and resolved_rcodesign is None:
        raise SignerError(
            "Neither `zsign.exe` nor `rcodesign.exe` was found.\n"
            f"Place `zsign.exe` in `{get_bin_dir()}` or on PATH (or set WINTOIOS_ZSIGN_PATH)."
        )

    with tempfile.TemporaryDirectory(prefix="wintoios_sign_") as tmp_dir:
        if stripped:
            source_ipa = Path(tmp_dir) / "stripped-unsigned.ipa"
            _strip_extensions_to_temp_ipa(unsigned_ipa, source_ipa, inspection.app_dir_name)

        if resolved_zsign is not None:
            rewrite_arg = effective_bundle_id if effective_bundle_id != inspection.bundle_id else None
            cmd = _build_zsign_command(
                zsign_bin=resolved_zsign,
                input_ipa=source_ipa,
                output_ipa=signed_ipa,
                mobileprovision=mobileprovision_path,
                p12_path=p12_path,
                p12_password=p12_password,
                key_pem_path=key_pem_path,
                cert_pem_path=cert_pem_path,
                bundle_id=rewrite_arg,
            )
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
            if proc.returncode != 0:
                detail = proc.stderr.strip() or proc.stdout.strip() or f"exit code {proc.returncode}"
                raise SignerError(f"zsign signing failed: {detail}")
            tool_used = "zsign"
        else:
            assert resolved_rcodesign is not None
            if p12_path is None:
                raise SignerError("rcodesign fallback requires a `.p12` certificate file.")
            _sign_with_rcodesign(
                rcodesign_bin=resolved_rcodesign,
                input_ipa=source_ipa,
                output_ipa=signed_ipa,
                mobileprovision=mobileprovision_path,
                p12_path=p12_path,
                p12_password=p12_password,
                bundle_id=effective_bundle_id if effective_bundle_id != inspection.bundle_id else None,
            )
            tool_used = "rcodesign"

    if not signed_ipa.is_file() or signed_ipa.stat().st_size == 0:
        raise SignerError(f"Signed IPA was not produced at {signed_ipa}")

    return SignResult(
        signed_ipa_path=signed_ipa,
        effective_bundle_id=effective_bundle_id,
        executable_name=inspection.executable_name,
        signer_tool=tool_used,
        stripped_extensions=stripped,
        warnings=warnings,
    )
