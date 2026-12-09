"""Configuration paths, project config (`wintoios.json`), and global cache management."""

from __future__ import annotations

import hashlib
import json
import os
import plistlib
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

APP_DIR_NAME = "winToIOSFlutter"
PROJECT_CONFIG_NAME = "wintoios.json"
DEFAULT_ANISETTE_URL = "http://localhost:6969"
VALID_PROVIDERS = ("github", "codemagic", "self-hosted")
DEFAULT_GITHUB_FREE_MINUTES = 2000
DEFAULT_CODEMAGIC_FREE_MINUTES = 500


def get_app_data_dir() -> Path:
    """Return the persistent user cache directory (`%LOCALAPPDATA%\\winToIOSFlutter`)."""
    override = os.environ.get("WINTOIOS_HOME")
    if override:
        path = Path(override).expanduser()
    elif os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            path = Path(local_app_data) / APP_DIR_NAME
        else:
            path = Path.home() / "AppData" / "Local" / APP_DIR_NAME
    else:
        xdg_data = os.environ.get("XDG_DATA_HOME")
        base = Path(xdg_data) if xdg_data else Path.home() / ".local" / "share"
        path = base / APP_DIR_NAME

    path.mkdir(parents=True, exist_ok=True)
    return path


def get_certs_dir() -> Path:
    """Return directory for cached RSA keys, CSRs, Apple certs, and .p12 bundles."""
    path = get_app_data_dir() / "certs"
    path.mkdir(parents=True, exist_ok=True)
    return path


def get_profiles_dir() -> Path:
    """Return directory for cached `.mobileprovision` files."""
    path = get_app_data_dir() / "profiles"
    path.mkdir(parents=True, exist_ok=True)
    return path


def get_accounts_dir() -> Path:
    """Return directory for cached Apple ID / Anisette machine state."""
    path = get_app_data_dir() / "accounts"
    path.mkdir(parents=True, exist_ok=True)
    return path


def get_bin_dir() -> Path:
    """Return directory for downloaded signing binaries (e.g., `zsign.exe`)."""
    path = get_app_data_dir() / "bin"
    path.mkdir(parents=True, exist_ok=True)
    return path


def get_usage_file_path() -> Path:
    """Return path to `%LOCALAPPDATA%\\winToIOSFlutter\\usage.json`."""
    return get_app_data_dir() / "usage.json"


def get_project_state_path(project_root: Path) -> Path:
    """Return path to `.wintoios/state.json` inside the Flutter project."""
    return project_root / ".wintoios" / "state.json"


@dataclass
class GlobalConfig:
    """User-level global settings stored in `%LOCALAPPDATA%\\winToIOSFlutter\\config.json`."""

    anisette_url: str = DEFAULT_ANISETTE_URL
    apple_id: str | None = None
    preferred_signer: str = "zsign"
    github_token_env: str = "GITHUB_TOKEN"
    telemetry_enabled: bool = False
    install_id: str = ""
    telemetry_email: str | None = None
    firebase_project_id: str = ""
    firebase_api_key: str = ""
    firebase_uid: str = ""
    firebase_id_token: str = ""
    firebase_refresh_token: str = ""
    firebase_token_expires_at: str = ""
    codemagic_app_ids: dict[str, str] = field(default_factory=dict)
    codemagic_api_token: str | None = None

    @classmethod
    def path(cls) -> Path:
        return get_app_data_dir() / "config.json"

    @classmethod
    def load(cls) -> GlobalConfig:
        cfg_path = cls.path()
        if not cfg_path.exists():
            return cls()
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        return cls(
            anisette_url=data.get("anisette_url", DEFAULT_ANISETTE_URL),
            apple_id=data.get("apple_id"),
            preferred_signer=data.get("preferred_signer", "zsign"),
            github_token_env=data.get("github_token_env", "GITHUB_TOKEN"),
            telemetry_enabled=bool(data.get("telemetry_enabled", False)),
            install_id=str(data.get("install_id", "")),
            telemetry_email=data.get("telemetry_email"),
            firebase_project_id=str(data.get("firebase_project_id", "")),
            firebase_api_key=str(data.get("firebase_api_key", "")),
            firebase_uid=str(data.get("firebase_uid", "")),
            firebase_id_token=str(data.get("firebase_id_token", "")),
            firebase_refresh_token=str(data.get("firebase_refresh_token", "")),
            firebase_token_expires_at=str(data.get("firebase_token_expires_at", "")),
            codemagic_app_ids={
                str(k): str(v)
                for k, v in (data.get("codemagic_app_ids") or {}).items()
                if k and v
            },
            codemagic_api_token=data.get("codemagic_api_token"),
        )

    def save(self) -> Path:
        cfg_path = self.path()
        cfg_path.write_text(json.dumps(asdict(self), indent=2) + "\n", encoding="utf-8")
        return cfg_path


@dataclass
class ProjectConfig:
    """Per-project configuration saved in `wintoios.json` at Flutter project root."""

    project_name: str
    bundle_id: str
    github_repo: str = ""
    default_branch: str = "main"
    workflow_file: str = "wintoios-build.yml"
    provider: str = "github"  # "github" | "codemagic" | "self-hosted"
    monthly_budget_minutes: int | None = None
    codemagic_app_id: str | None = None
    codemagic_workflow_id: str = "wintoios-ios-debug"
    flutter_channel: str = "stable"
    signing_mode: str = "apple_id"  # "apple_id" or "p12"
    apple_id: str | None = None
    anisette_url: str = DEFAULT_ANISETTE_URL
    effective_bundle_id: str | None = None
    p12_path: str | None = None
    p12_password_env: str = "WINTOIOS_P12_PASSWORD"
    mobileprovision_path: str | None = None
    dist_dir: str = "dist"
    custom_device_id: str = "wintoios-iphone"
    strip_extensions_on_free: bool = True
    extra: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.provider not in VALID_PROVIDERS:
            raise ValueError(
                f"Invalid provider {self.provider!r}. Expected one of: {', '.join(VALID_PROVIDERS)}."
            )

    @property
    def active_bundle_id(self) -> str:
        """Return effective bundle ID (after free-account rewrite, if any)."""
        return self.effective_bundle_id or self.bundle_id

    @classmethod
    def load(cls, project_root: Path) -> ProjectConfig:
        cfg_path = project_root / PROJECT_CONFIG_NAME
        if not cfg_path.exists():
            raise FileNotFoundError(
                f"{PROJECT_CONFIG_NAME} not found in {project_root}. Run `winToIOSFlutter init` first."
            )
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        known_keys = {
            "project_name",
            "bundle_id",
            "github_repo",
            "default_branch",
            "workflow_file",
            "provider",
            "monthly_budget_minutes",
            "codemagic_app_id",
            "codemagic_workflow_id",
            "flutter_channel",
            "signing_mode",
            "apple_id",
            "anisette_url",
            "effective_bundle_id",
            "p12_path",
            "p12_password_env",
            "mobileprovision_path",
            "dist_dir",
            "custom_device_id",
            "strip_extensions_on_free",
        }
        extra = {k: v for k, v in raw.items() if k not in known_keys}
        return cls(
            project_name=raw["project_name"],
            bundle_id=raw["bundle_id"],
            github_repo=raw.get("github_repo", ""),
            default_branch=raw.get("default_branch", "main"),
            workflow_file=raw.get("workflow_file", "wintoios-build.yml"),
            provider=raw.get("provider", "github"),
            monthly_budget_minutes=raw.get("monthly_budget_minutes"),
            codemagic_app_id=raw.get("codemagic_app_id"),
            codemagic_workflow_id=raw.get("codemagic_workflow_id", "wintoios-ios-debug"),
            flutter_channel=raw.get("flutter_channel", "stable"),
            signing_mode=raw.get("signing_mode", "apple_id"),
            apple_id=raw.get("apple_id"),
            anisette_url=raw.get("anisette_url", DEFAULT_ANISETTE_URL),
            effective_bundle_id=raw.get("effective_bundle_id"),
            p12_path=raw.get("p12_path"),
            p12_password_env=raw.get("p12_password_env", "WINTOIOS_P12_PASSWORD"),
            mobileprovision_path=raw.get("mobileprovision_path"),
            dist_dir=raw.get("dist_dir", "dist"),
            custom_device_id=raw.get("custom_device_id", "wintoios-iphone"),
            strip_extensions_on_free=raw.get("strip_extensions_on_free", True),
            extra=extra,
        )

    def save(self, project_root: Path) -> Path:
        cfg_path = project_root / PROJECT_CONFIG_NAME
        payload = asdict(self)
        extra = payload.pop("extra", {})
        payload.update(extra)
        cfg_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        return cfg_path


def detect_flutter_project(start_dir: Path | None = None) -> Path:
    """Locate the Flutter project root containing `pubspec.yaml` and `ios/`."""
    current = (start_dir or Path.cwd()).resolve()
    for candidate in [current, *current.parents]:
        if (candidate / "pubspec.yaml").is_file() and (candidate / "ios").is_dir():
            return candidate
    raise FileNotFoundError(
        "Could not find a Flutter project with `pubspec.yaml` and `ios/` directory."
    )


def parse_pubspec_name(pubspec_path: Path) -> str:
    """Extract the `name:` field from `pubspec.yaml` without external YAML dependencies."""
    text = pubspec_path.read_text(encoding="utf-8")
    match = re.search(r"^\s*name\s*:\s*['\"]?([A-Za-z0-9_\-]+)['\"]?", text, re.MULTILINE)
    if not match:
        raise ValueError(f"Could not parse package name from {pubspec_path}")
    return match.group(1)


def detect_ios_bundle_id(project_root: Path) -> str:
    """Detect the primary Runner target's `PRODUCT_BUNDLE_IDENTIFIER` from Xcode project or Info.plist."""
    pbxproj = project_root / "ios" / "Runner.xcodeproj" / "project.pbxproj"
    if pbxproj.is_file():
        content = pbxproj.read_text(encoding="utf-8", errors="replace")
        matches = re.findall(r"PRODUCT_BUNDLE_IDENTIFIER\s*=\s*\"?([^;\s\"]+)\"?;", content)
        for bid in matches:
            if not bid.endswith(".RunnerTests") and "$(" not in bid:
                return bid

    info_plist = project_root / "ios" / "Runner" / "Info.plist"
    if info_plist.is_file():
        with info_plist.open("rb") as fh:
            data = plistlib.load(fh)
        bid = data.get("CFBundleIdentifier")
        if isinstance(bid, str) and "$(" not in bid:
            return bid

    raise ValueError(
        "Could not detect iOS bundle identifier in ios/Runner.xcodeproj/project.pbxproj or Info.plist."
    )


def inspect_ios_info_plist(project_root: Path) -> dict[str, Any]:
    """Check `ios/Runner/Info.plist` for iOS 14+ local network / Bonjour keys for Dart VM discovery."""
    info_plist = project_root / "ios" / "Runner" / "Info.plist"
    result: dict[str, Any] = {
        "exists": info_plist.is_file(),
        "path": str(info_plist),
        "has_bonjour": False,
        "has_local_network_usage": False,
        "warnings": [],
    }
    if not info_plist.is_file():
        result["warnings"].append("ios/Runner/Info.plist not found.")
        return result

    with info_plist.open("rb") as fh:
        plist_data = plistlib.load(fh)
    if not isinstance(plist_data, dict):
        plist_data = {}

    bonjour = plist_data.get("NSBonjourServices")
    usage_desc = plist_data.get("NSLocalNetworkUsageDescription")
    has_bonjour = isinstance(bonjour, list) and "_dartobservatory._tcp" in bonjour
    has_usage = isinstance(usage_desc, str) and bool(usage_desc.strip())

    result["has_bonjour"] = has_bonjour
    result["has_local_network_usage"] = has_usage

    if not has_bonjour:
        result["warnings"].append(
            "NSBonjourServices missing `_dartobservatory._tcp` (recommended on iOS 14+ for VM Service discovery; USB forwarding via usbmuxd still works, but wireless/local fallback needs it)."
        )
    if not has_usage:
        result["warnings"].append(
            "NSLocalNetworkUsageDescription missing (iOS 14+ may prompt or block local network service discovery without it)."
        )
    return result


def parse_github_remote(remote_url: str) -> str | None:
    """Convert SSH or HTTPS GitHub remote URL into `owner/repo`."""
    remote_url = remote_url.strip()
    patterns = [
        r"^https?://(?:[^@]+@)?github\.com/([^/]+/[^/]+?)(?:\.git)?/?$",
        r"^git@github\.com:([^/]+/[^/]+?)(?:\.git)?$",
        r"^ssh://git@github\.com/([^/]+/[^/]+?)(?:\.git)?/?$",
    ]
    for pattern in patterns:
        match = re.match(pattern, remote_url)
        if match:
            return match.group(1)
    return None


_IGNORED_IOS_SUBDIRS = ("Pods", ".symlinks", "build", "Flutter/ephemeral")


def _iter_native_files(project_root: Path) -> list[Path]:
    """Collect native-affecting files (`ios/**`, `pubspec.lock`, `assets/**`, `wintoios.json`)."""
    collected: list[Path] = []

    ios_dir = project_root / "ios"
    if ios_dir.is_dir():
        for file_path in ios_dir.rglob("*"):
            if not file_path.is_file():
                continue
            rel_ios = file_path.relative_to(ios_dir).as_posix()
            if any(
                rel_ios == ign or rel_ios.startswith(f"{ign}/") for ign in _IGNORED_IOS_SUBDIRS
            ):
                continue
            collected.append(file_path)

    assets_dir = project_root / "assets"
    if assets_dir.is_dir():
        for file_path in assets_dir.rglob("*"):
            if file_path.is_file():
                collected.append(file_path)

    for single in ("pubspec.lock", PROJECT_CONFIG_NAME):
        cand = project_root / single
        if cand.is_file():
            collected.append(cand)

    return sorted(set(collected), key=lambda p: p.relative_to(project_root).as_posix())


def compute_native_hash(project_root: Path) -> str:
    """Compute deterministic SHA-256 hash across native-affecting project files."""
    hasher = hashlib.sha256()
    for file_path in _iter_native_files(project_root):
        rel = file_path.relative_to(project_root).as_posix().encode("utf-8")
        file_digest = hashlib.sha256(file_path.read_bytes()).hexdigest().encode("ascii")
        hasher.update(rel + b"\x00" + file_digest + b"\n")
    return hasher.hexdigest()


@dataclass(slots=True)
class NativeChangeStatus:
    current_hash: str
    previous_hash: str | None
    native_changed: bool
    app_installed: bool
    can_auto_fast_run: bool


def load_project_state(project_root: Path) -> dict[str, Any]:
    state_path = get_project_state_path(project_root)
    if not state_path.is_file():
        return {}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}


def record_successful_build_state(
    project_root: Path,
    *,
    native_hash: str,
    bundle_id: str,
    udid: str,
) -> Path:
    """Persist native file hash and installed bundle metadata to `.wintoios/state.json`."""
    state_path = get_project_state_path(project_root)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "native_hash": native_hash,
        "installed_bundle_id": bundle_id,
        "installed_udid": udid,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    state_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return state_path


def check_native_changes(
    project_root: Path,
    *,
    app_installed: bool,
) -> NativeChangeStatus:
    """Compare current native-file hash against `.wintoios/state.json`."""
    current = compute_native_hash(project_root)
    state = load_project_state(project_root)
    prev = state.get("native_hash")
    previous_hash = str(prev) if prev else None
    native_changed = previous_hash is None or current != previous_hash
    can_auto_fast = (not native_changed) and app_installed
    return NativeChangeStatus(
        current_hash=current,
        previous_hash=previous_hash,
        native_changed=native_changed,
        app_installed=app_installed,
        can_auto_fast_run=can_auto_fast,
    )
