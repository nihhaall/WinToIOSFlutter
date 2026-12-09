"""Dart VM Service URI regex extraction and iOS untrusted-profile log heuristics."""

from __future__ import annotations

import re
from dataclasses import dataclass

# Exact VM Service URI pattern on iOS Flutter logs
VM_SERVICE_URI_REGEX = re.compile(r"https?://127\.0\.0\.1:(\d+)/([A-Za-z0-9_\-=]+/?)")
_NO_AUTH_URI_REGEX = re.compile(r"https?://127\.0\.0\.1:(\d+)/?(?=[\s\"'\)\]]|$)")
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[mK]")

_UNTRUSTED_PATTERNS = (
    "untrusted",
    "0xe8008015",
    "developer app certificate",
    "not been explicitly trusted",
    "verify developer",
    "code signature invalid",
)


@dataclass(slots=True, frozen=True)
class VMServiceMatch:
    """Parsed Dart VM Service URI components from iOS device logs."""

    raw_uri: str
    device_port: int
    auth_token: str

    def build_local_debug_uri(self, local_port: int) -> str:
        """Construct local forwarded `--debug-uri=http://127.0.0.1:<local_port>/<token>/`."""
        token = self.auth_token.strip("/")
        if token:
            return f"http://127.0.0.1:{local_port}/{token}/"
        return f"http://127.0.0.1:{local_port}/"


def strip_ansi(text: str) -> str:
    return _ANSI_ESCAPE_RE.sub("", text)


def parse_vm_service_uri(log_line: str) -> VMServiceMatch | None:
    """Extract Dart VM Service URI (`http://127.0.0.1:<port>/<token>/`) from a device log line."""
    clean = strip_ansi(log_line)
    match = VM_SERVICE_URI_REGEX.search(clean)
    if match:
        port = int(match.group(1))
        token = match.group(2).rstrip("/")
        return VMServiceMatch(
            raw_uri=match.group(0),
            device_port=port,
            auth_token=token,
        )

    # Support auth-code-disabled debug builds if present
    if "vm service" in clean.lower() or "observatory" in clean.lower():
        no_auth = _NO_AUTH_URI_REGEX.search(clean)
        if no_auth:
            return VMServiceMatch(
                raw_uri=no_auth.group(0),
                device_port=int(no_auth.group(1)),
                auth_token="",
            )

    return None


def detect_untrusted_developer_hint(log_line: str) -> bool:
    """Return True if a device log line indicates an untrusted developer certificate prompt."""
    lower = strip_ansi(log_line).lower()
    return any(pattern in lower for pattern in _UNTRUSTED_PATTERNS)
