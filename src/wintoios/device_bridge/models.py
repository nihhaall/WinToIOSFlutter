"""Data models for connected iOS devices and diagnostic checks."""

from __future__ import annotations

import re
from dataclasses import dataclass, field


def parse_ios_major_version(version_str: str) -> int:
    """Parse major iOS version number from strings like `'17.4.1'` or `'18.0'`."""
    match = re.match(r"^\s*(\d+)", version_str or "")
    return int(match.group(1)) if match else 0


@dataclass(slots=True)
class IOSDevice:
    """Represents a connected iOS/iPadOS device."""

    udid: str
    name: str
    product_type: str
    ios_version: str
    connection_type: str = "USB"
    developer_mode_enabled: bool | None = None
    ddi_mounted: bool | None = None

    @property
    def major_version(self) -> int:
        return parse_ios_major_version(self.ios_version)

    @property
    def requires_tunnel(self) -> bool:
        """iOS 17+ requires RemoteXPC/RSD tunnel (handled automatically in userspace by pymobiledevice3)."""
        return self.major_version >= 17


@dataclass(slots=True)
class DoctorCheck:
    """Single check item reported by `winToIOSFlutter doctor`."""

    name: str
    ok: bool
    summary: str
    fix_hint: str = ""
    optional: bool = False
    details: list[str] = field(default_factory=list)
