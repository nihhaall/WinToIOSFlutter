"""Anisette v3 / v1 client and Windows local ADI availability checks."""

from __future__ import annotations

import json
import os
import re
import subprocess
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from wintoios.config import DEFAULT_ANISETTE_URL, get_accounts_dir

DEFAULT_CLIENT_INFO = (
    "<MacBookPro18,3> <macOS;14.5;23F79> "
    "<com.apple.AuthKit/1 (com.apple.akd/1.0)>"
)
DEFAULT_ROUTING_INFO = "17106176"
PUBLIC_ANISETTE_FALLBACK_URLS: tuple[str, ...] = (
    "https://ani3server.fly.dev",
    "https://mac-ani.jkcoxson.com",
    "https://ani.jaydenha.uk",
    "https://anisette.crystall1ne.dev",
    "https://omni.ethxn.xyz",
    "https://ani.xu30.top",
)


class AnisetteError(RuntimeError):
    """Raised when Anisette headers cannot be fetched or provisioned."""


@dataclass(slots=True)
class AnisetteData:
    """Cryptographic machine telemetry required by Apple GSA & Developer Services."""

    machine_id: str  # X-Apple-I-MD-M
    one_time_password: str  # X-Apple-I-MD
    routing_info: str = DEFAULT_ROUTING_INFO  # X-Apple-I-MD-RINFO
    device_id: str = ""  # X-Mme-Device-Id
    local_user_id: str = ""  # X-Apple-I-MD-LU
    serial_number: str = "0"  # X-Apple-I-SRL-NO
    client_info: str = DEFAULT_CLIENT_INFO  # X-Mme-Client-Info
    client_time: str = ""  # X-Apple-I-Client-Time
    timezone_name: str = "UTC"  # X-Apple-I-TimeZone
    locale: str = "en_US"  # X-Apple-Locale

    def __post_init__(self) -> None:
        if not self.device_id:
            self.device_id = str(uuid.uuid4()).upper()
        if not self.client_time:
            self.client_time = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def to_headers(self) -> dict[str, str]:
        """Return HTTP headers expected by `gsa.apple.com` and `developerservices2.apple.com`."""
        headers = {
            "X-Apple-I-MD": self.one_time_password,
            "X-Apple-I-MD-M": self.machine_id,
            "X-Apple-I-MD-RINFO": self.routing_info,
            "X-Mme-Device-Id": self.device_id,
            "X-MMe-Client-Info": self.client_info,
            "X-Apple-I-Client-Time": self.client_time,
            "X-Apple-I-TimeZone": self.timezone_name,
            "X-Apple-Locale": self.locale,
            "X-Apple-I-SRL-NO": self.serial_number or "0",
        }
        if self.local_user_id:
            headers["X-Apple-I-MD-LU"] = self.local_user_id
        return headers

    def to_cpd(self) -> dict[str, Any]:
        """Return Client Provided Data (`cpd`) dictionary embedded inside GSA XML plists."""
        cpd: dict[str, Any] = {
            "bootstrap": True,
            "icscrec": True,
            "pbe": False,
            "prkgen": True,
            "svct": "iCloud",
            "loc": self.locale,
            "X-Apple-I-Client-Time": self.client_time,
            "X-Apple-I-MD": self.one_time_password,
            "X-Apple-I-MD-M": self.machine_id,
            "X-Apple-I-MD-RINFO": self.routing_info,
            "X-Apple-I-SRL-NO": self.serial_number or "0",
            "X-Apple-I-TimeZone": self.timezone_name,
            "X-Apple-Locale": self.locale,
            "X-Mme-Device-Id": self.device_id,
        }
        if self.local_user_id:
            cpd["X-Apple-I-MD-LU"] = self.local_user_id
        return cpd


def detect_local_itunes_adi() -> dict[str, Any]:
    """Check whether Apple iTunes / Apple Devices ADI libraries exist on Windows."""
    if os.name != "nt":
        return {"available": False, "reason": "Local iTunes ADI detection only applies on Windows."}

    program_files = [
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")),
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")),
        Path(os.environ.get("CommonProgramFiles", r"C:\Program Files\Common Files")),
        Path(os.environ.get("CommonProgramFiles(x86)", r"C:\Program Files (x86)\Common Files")),
    ]
    candidates = [
        base / rel
        for base in program_files
        for rel in (
            "Apple/Apple Application Support/CoreADI.dll",
            "Apple/Internet Services/AOSKit.dll",
            "Apple/Mobile Device Support/iTunesMobileDevice.dll",
        )
    ]
    found = [str(p) for p in candidates if p.is_file()]
    return {
        "available": any("CoreADI.dll" in p or "AOSKit.dll" in p for p in found),
        "found_libraries": found,
    }


class AnisetteClient:
    """Client supporting Anisette v3 session servers and stateless v1/compat JSON endpoints."""

    def __init__(
        self,
        base_url: str | None = None,
        *,
        state_path: Path | None = None,
        http_client: httpx.Client | None = None,
        timeout: float = 20.0,
    ) -> None:
        env_url = os.environ.get("WINTOIOS_ANISETTE_URL")
        self.base_url = (base_url or env_url or DEFAULT_ANISETTE_URL).rstrip("/")
        self.state_path = state_path or (get_accounts_dir() / "anisette_v3_state.json")
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(timeout=timeout)

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> AnisetteClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _load_state(self) -> dict[str, str]:
        if self.state_path.is_file():
            try:
                data = json.loads(self.state_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return {str(k): str(v) for k, v in data.items()}
            except (json.JSONDecodeError, OSError):
                pass
        return {
            "identifier": str(uuid.uuid4()).upper(),
            "adi_pb": "",
        }

    def _save_state(self, state: dict[str, str]) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")

    @staticmethod
    def _parse_headers_payload(payload: dict[str, Any], default_device_id: str = "") -> AnisetteData:
        otp = payload.get("X-Apple-I-MD") or payload.get("one_time_password") or ""
        machine_id = payload.get("X-Apple-I-MD-M") or payload.get("machine_id") or ""
        if not otp or not machine_id:
            raise AnisetteError(
                "Anisette server response did not include X-Apple-I-MD and X-Apple-I-MD-M."
            )
        return AnisetteData(
            machine_id=str(machine_id),
            one_time_password=str(otp),
            routing_info=str(payload.get("X-Apple-I-MD-RINFO") or DEFAULT_ROUTING_INFO),
            device_id=str(
                payload.get("X-Mme-Device-Id") or default_device_id or str(uuid.uuid4()).upper()
            ),
            local_user_id=str(payload.get("X-Apple-I-MD-LU") or ""),
            serial_number=str(payload.get("X-Apple-I-SRL-NO") or "0"),
            client_info=re.sub(
                r"com\.apple\.dt\.Xcode/[^\s\)]+",
                "com.apple.akd/1.0",
                str(
                    payload.get("X-MMe-Client-Info")
                    or payload.get("X-Mme-Client-Info")
                    or DEFAULT_CLIENT_INFO
                ),
            ),
            client_time=str(payload.get("X-Apple-I-Client-Time") or ""),
            timezone_name=str(payload.get("X-Apple-I-TimeZone") or "UTC"),
            locale=str(payload.get("X-Apple-Locale") or "en_US"),
        )

    def get_data(self) -> AnisetteData:
        """Fetch fresh Anisette headers from configured Anisette v3 or v1 server."""
        state = self._load_state()
        try:
            root_resp = self._client.get(f"{self.base_url}/")
        except httpx.HTTPError as exc:
            raise AnisetteError(
                f"Could not reach Anisette server at {self.base_url}: {exc}\n"
                "Tip: Run a local Anisette v3 server (`docker run -d -p 6969:6969 "
                "dadoum/anisette-v3-server`) or set `anisette_url` in wintoios.json / "
                "WINTOIOS_ANISETTE_URL."
            ) from exc

        if root_resp.status_code == 200:
            try:
                payload = root_resp.json()
            except ValueError:
                payload = {}
            if isinstance(payload, dict) and ("X-Apple-I-MD" in payload or "machine_id" in payload):
                return self._parse_headers_payload(payload, state["identifier"])

        # Anisette v3 session-based endpoints (/start -> /get_headers -> /end or /v3/get_headers)
        last_err: Exception | str = f"HTTP {root_resp.status_code}"
        for headers_path in ("/v3/get_headers", "/get_headers"):
            session_started = False
            try:
                start_resp = self._client.post(
                    f"{self.base_url}/start",
                    json={"identifier": state["identifier"], "adi_pb": state.get("adi_pb", "")},
                )
                start_payload: dict[str, Any] = {}
                if start_resp.status_code < 400:
                    session_started = True
                    try:
                        maybe = start_resp.json()
                        if isinstance(maybe, dict):
                            start_payload = maybe
                    except ValueError:
                        pass

                req_body = {
                    "identifier": state["identifier"],
                    "adi_pb": state.get("adi_pb", ""),
                    **start_payload,
                }
                hdr_resp = self._client.post(f"{self.base_url}{headers_path}", json=req_body)
                if hdr_resp.status_code == 404:
                    continue
                hdr_resp.raise_for_status()
                hdr_payload = hdr_resp.json()
                if isinstance(hdr_payload, dict):
                    if hdr_payload.get("adi_pb"):
                        state["adi_pb"] = str(hdr_payload["adi_pb"])
                        self._save_state(state)
                    return self._parse_headers_payload(hdr_payload, state["identifier"])
            except httpx.HTTPError as exc:
                last_err = exc
                continue
            finally:
                if session_started:
                    try:
                        self._client.post(
                            f"{self.base_url}/end",
                            json={"identifier": state["identifier"]},
                        )
                    except httpx.HTTPError:
                        pass
        else:
            raise AnisetteError(
                f"Anisette server at {self.base_url} did not return valid v1/v3 headers ({last_err})."
            )

        raise AnisetteError(f"Anisette server at {self.base_url} returned an unexpected response.")


def _try_start_docker_anisette() -> bool:
    """Best-effort attempt to start an existing stopped `anisette` Docker container."""
    try:
        proc = subprocess.run(
            ["docker", "start", "anisette"],
            capture_output=True,
            text=True,
            timeout=12,
            check=False,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def resolve_working_anisette_url(
    configured_url: str,
    *,
    confirm_public_fallback: Callable[[str], bool] | None = None,
    on_status: Callable[[str], None] | None = None,
    fallback_urls: tuple[str, ...] = PUBLIC_ANISETTE_FALLBACK_URLS,
) -> str:
    """Verify Anisette server reachability; auto-start Docker container or fall back to public Anisette v3."""
    env_url = os.environ.get("WINTOIOS_ANISETTE_URL", "").strip()
    target = (configured_url or env_url or DEFAULT_ANISETTE_URL).rstrip("/")

    try:
        with AnisetteClient(target, timeout=5.0) as client:
            client.get_data()
        return target
    except AnisetteError as primary_err:
        if target != DEFAULT_ANISETTE_URL.rstrip("/"):
            raise primary_err

        if on_status:
            on_status("Local Anisette not responding; trying `docker start anisette`...")
        if _try_start_docker_anisette():
            try:
                with AnisetteClient(target, timeout=6.0) as client:
                    client.get_data()
                return target
            except AnisetteError:
                pass

        if confirm_public_fallback is None:
            raise primary_err

        prompt_msg = (
            f"Local Anisette at {target} is not running (Docker Desktop unavailable).\n"
            "Use a live public SideStore Anisette v3 server instead (no Docker needed)?"
        )
        if not confirm_public_fallback(prompt_msg):
            raise primary_err

        if on_status:
            on_status("Finding a reachable public Anisette v3 server...")
        for candidate in fallback_urls:
            try:
                with AnisetteClient(candidate, timeout=6.0) as client:
                    client.get_data()
                if on_status:
                    on_status(f"Using public Anisette server: {candidate}")
                return candidate
            except AnisetteError:
                continue
        raise primary_err
