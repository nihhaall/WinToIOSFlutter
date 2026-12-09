"""Parser and validator for Apple `.mobileprovision` profiles (no macOS required)."""

from __future__ import annotations

import fnmatch
import plistlib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class MobileProvisionError(ValueError):
    """Raised when a `.mobileprovision` file cannot be parsed or fails validation."""


@dataclass(slots=True)
class MobileProvisionInfo:
    path: Path
    uuid: str
    name: str
    team_id: str
    team_name: str
    application_identifier: str
    bundle_id_pattern: str
    provisioned_devices: list[str]
    creation_date: datetime | None
    expiration_date: datetime | None
    get_task_allow: bool
    entitlements: dict[str, Any]

    def is_expired(self, now: datetime | None = None) -> bool:
        if self.expiration_date is None:
            return False
        ref = now or datetime.now(timezone.utc)
        exp = self.expiration_date
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        return exp <= ref

    def allows_device(self, udid: str) -> bool:
        if not self.provisioned_devices:
            # Enterprise / App Store or wildcard-all-devices profile
            return True
        target = udid.strip().lower()
        return any(d.strip().lower() == target for d in self.provisioned_devices)

    def matches_bundle_id(self, bundle_id: str) -> bool:
        if not self.bundle_id_pattern:
            return False
        if self.bundle_id_pattern == "*":
            return True
        return fnmatch.fnmatchcase(bundle_id, self.bundle_id_pattern)


def extract_plist_bytes_from_mobileprovision(raw_bytes: bytes) -> bytes:
    """Extract the embedded XML property list from a CMS/PKCS#7 `.mobileprovision` blob."""
    start = raw_bytes.find(b"<?xml")
    if start == -1:
        start = raw_bytes.find(b"<plist")
    end = raw_bytes.find(b"</plist>")
    if start == -1 or end == -1 or end <= start:
        raise MobileProvisionError("Could not locate XML plist payload inside .mobileprovision.")
    return raw_bytes[start : end + len(b"</plist>")]


def parse_mobileprovision(path: Path) -> MobileProvisionInfo:
    """Parse an Apple `.mobileprovision` file into structured metadata."""
    if not path.is_file():
        raise MobileProvisionError(f"Provisioning profile not found: {path}")

    xml_bytes = extract_plist_bytes_from_mobileprovision(path.read_bytes())
    try:
        data = plistlib.loads(xml_bytes)
    except Exception as exc:
        raise MobileProvisionError(f"Invalid plist inside {path}: {exc}") from exc

    if not isinstance(data, dict):
        raise MobileProvisionError(f"Unexpected plist root inside {path}.")

    entitlements = data.get("Entitlements") or {}
    if not isinstance(entitlements, dict):
        entitlements = {}

    team_ids = data.get("TeamIdentifier") or []
    team_id = str(team_ids[0]) if team_ids else str(entitlements.get("com.apple.developer.team-identifier") or "")

    app_id = str(entitlements.get("application-identifier") or "")
    prefix = f"{team_id}."
    bundle_pattern = app_id[len(prefix) :] if team_id and app_id.startswith(prefix) else app_id

    devices_raw = data.get("ProvisionedDevices") or []
    devices = [str(d) for d in devices_raw] if isinstance(devices_raw, list) else []

    creation = data.get("CreationDate") if isinstance(data.get("CreationDate"), datetime) else None
    expiration = data.get("ExpirationDate") if isinstance(data.get("ExpirationDate"), datetime) else None

    return MobileProvisionInfo(
        path=path,
        uuid=str(data.get("UUID") or ""),
        name=str(data.get("Name") or path.stem),
        team_id=team_id,
        team_name=str(data.get("TeamName") or ""),
        application_identifier=app_id,
        bundle_id_pattern=bundle_pattern,
        provisioned_devices=devices,
        creation_date=creation,
        expiration_date=expiration,
        get_task_allow=bool(entitlements.get("get-task-allow", False)),
        entitlements=dict(entitlements),
    )
