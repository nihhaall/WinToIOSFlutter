"""Apple Developer Services (`QH65B2`) client for free 7-day provisioning."""

from __future__ import annotations

import hashlib
import json
import plistlib
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
from cryptography import x509
from cryptography.hazmat.primitives import serialization

from wintoios.apple_auth.anisette import AnisetteClient
from wintoios.apple_auth.gsa import GSASession, create_apple_ssl_context
from wintoios.config import get_certs_dir, get_profiles_dir
from wintoios.signer.csr import generate_key_and_csr, save_certificate_bundle

PORTAL_BASE_URL = "https://developerservices2.apple.com/services/QH65B2"
PROTOCOL_VERSION = "QH65B2"
CLIENT_ID = "XABBG36SBA"


class ApplePortalError(RuntimeError):
    """Raised when Apple Developer Services returns an error response."""

    def __init__(self, message: str, result_code: int | None = None) -> None:
        super().__init__(message)
        self.result_code = result_code


@dataclass(slots=True)
class DeveloperTeam:
    team_id: str
    name: str
    team_type: str
    is_free: bool


@dataclass(slots=True)
class DeviceRecord:
    device_id: str
    udid: str
    name: str


@dataclass(slots=True)
class AppIdRecord:
    app_id_id: str
    requested_bundle_id: str
    effective_bundle_id: str
    name: str
    rewritten: bool = False


@dataclass(slots=True)
class ProvisioningBundle:
    team: DeveloperTeam
    device: DeviceRecord
    app_id: AppIdRecord
    key_pem_path: Path
    cert_pem_path: Path
    p12_path: Path
    p12_password: str
    mobileprovision_path: Path


def build_free_bundle_id(original_bundle_id: str, team_id: str) -> str:
    """Create a deterministic, collision-resistant bundle ID for free Apple IDs."""
    team_hash = hashlib.sha1(team_id.encode("utf-8")).hexdigest()[:8]
    tail = original_bundle_id.split(".")[-1]
    slug = re.sub(r"[^A-Za-z0-9\-]", "", tail).lower() or "app"
    return f"com.wto.{team_hash}.{slug}"


def _format_portal_error(code: int, message: str) -> str:
    hints = {
        1100: "Apple session expired. Re-run authentication.",
        2170: "You must accept updated Apple Developer agreements at https://developer.apple.com/account.",
        2210: "Apple Developer Program terms require acceptance at https://developer.apple.com/account.",
        7460: "Maximum number of free development certificates reached (usually 2). Revoke an old certificate or delete unused certs.",
        9401: "Bundle identifier is already claimed on Apple's portal; a personal bundle ID rewrite is required.",
    }
    hint = hints.get(code, "")
    return f"Apple Developer Portal error ({code}): {message}" + (f"\nHint: {hint}" if hint else "")


class AppleDeveloperPortalClient:
    """Client for Apple `developerservices2.apple.com/services/QH65B2/*` plist actions."""

    def __init__(
        self,
        session: GSASession,
        anisette: AnisetteClient,
        *,
        http_client: httpx.Client | None = None,
        base_url: str = PORTAL_BASE_URL,
        timeout: float = 30.0,
    ) -> None:
        self.session = session
        self.anisette = anisette
        self.base_url = base_url.rstrip("/")
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(
            timeout=timeout, verify=create_apple_ssl_context()
        )

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> AppleDeveloperPortalClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _request(self, action: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        anisette_data = self.anisette.get_data()
        payload: dict[str, Any] = {
            "clientId": CLIENT_ID,
            "protocolVersion": PROTOCOL_VERSION,
            "requestId": str(uuid.uuid4()).upper(),
            "userLocale": ["en_US"],
            **(params or {}),
        }
        headers = {
            "Content-Type": "text/x-xml-plist",
            "Accept": "text/x-xml-plist",
            "User-Agent": "Xcode",
            "X-Apple-App-Info": "com.apple.gs.xcode.auth",
            "X-Apple-GS-Token": self.session.xcode_gs_token,
            "X-Apple-I-Identity-Id": self.session.adsid,
            **anisette_data.to_headers(),
        }
        url = f"{self.base_url}/{action}?clientId={CLIENT_ID}"
        resp = self._client.post(
            url,
            content=plistlib.dumps(payload, fmt=plistlib.FMT_XML),
            headers=headers,
        )
        resp.raise_for_status()
        data = plistlib.loads(resp.content)
        if not isinstance(data, dict):
            raise ApplePortalError(f"Invalid plist response from {action}.")
        code = int(data.get("resultCode", 0))
        if code != 0:
            msg = str(data.get("userString") or data.get("resultString") or "Unknown error")
            raise ApplePortalError(_format_portal_error(code, msg), result_code=code)
        return data

    def list_teams(self) -> list[DeveloperTeam]:
        data = self._request("listTeams.action")
        teams: list[DeveloperTeam] = []
        for item in data.get("teams", []):
            if not isinstance(item, dict):
                continue
            team_type = str(item.get("type") or "")
            is_free = "free" in team_type.lower() or "personal" in str(item.get("name") or "").lower()
            teams.append(
                DeveloperTeam(
                    team_id=str(item["teamId"]),
                    name=str(item.get("name") or item["teamId"]),
                    team_type=team_type or ("Free" if is_free else "Individual"),
                    is_free=is_free,
                )
            )
        if not teams:
            raise ApplePortalError("No Apple Developer teams found for this Apple ID.")
        return teams

    def list_devices(self, team_id: str) -> list[DeviceRecord]:
        data = self._request("listDevices.action", {"teamId": team_id})
        devices: list[DeviceRecord] = []
        for item in data.get("devices", []):
            if not isinstance(item, dict):
                continue
            devices.append(
                DeviceRecord(
                    device_id=str(item.get("deviceId") or ""),
                    udid=str(item.get("deviceNumber") or ""),
                    name=str(item.get("name") or "iOS Device"),
                )
            )
        return devices

    def ensure_device(self, team_id: str, udid: str, device_name: str = "iPhone") -> DeviceRecord:
        existing = self.list_devices(team_id)
        for dev in existing:
            if dev.udid.lower() == udid.lower():
                return dev
        data = self._request(
            "addDevice.action",
            {
                "teamId": team_id,
                "deviceNumber": udid,
                "name": device_name,
            },
        )
        dev = data.get("device") or {}
        return DeviceRecord(
            device_id=str(dev.get("deviceId") or ""),
            udid=str(dev.get("deviceNumber") or udid),
            name=str(dev.get("name") or device_name),
        )

    def list_app_ids(self, team_id: str) -> list[AppIdRecord]:
        data = self._request("listAppIds.action", {"teamId": team_id})
        records: list[AppIdRecord] = []
        for item in data.get("appIds", []):
            if not isinstance(item, dict):
                continue
            ident = str(item.get("identifier") or "")
            records.append(
                AppIdRecord(
                    app_id_id=str(item.get("appIdId") or ""),
                    requested_bundle_id=ident,
                    effective_bundle_id=ident,
                    name=str(item.get("name") or ident),
                )
            )
        return records

    def ensure_app_id(
        self,
        team_id: str,
        bundle_id: str,
        app_name: str,
        *,
        is_free: bool = True,
    ) -> AppIdRecord:
        existing = self.list_app_ids(team_id)
        alt_bundle_id = build_free_bundle_id(bundle_id, team_id)

        for rec in existing:
            if rec.effective_bundle_id == bundle_id:
                return rec
        if is_free:
            for rec in existing:
                if rec.effective_bundle_id == alt_bundle_id:
                    return AppIdRecord(
                        app_id_id=rec.app_id_id,
                        requested_bundle_id=bundle_id,
                        effective_bundle_id=alt_bundle_id,
                        name=rec.name,
                        rewritten=True,
                    )

        clean_name = re.sub(r"[^A-Za-z0-9 ]", "", app_name).strip() or "FlutterApp"
        try:
            data = self._request(
                "addAppId.action",
                {
                    "teamId": team_id,
                    "identifier": bundle_id,
                    "name": clean_name,
                },
            )
            app_obj = data.get("appId") or {}
            return AppIdRecord(
                app_id_id=str(app_obj.get("appIdId") or ""),
                requested_bundle_id=bundle_id,
                effective_bundle_id=bundle_id,
                name=clean_name,
                rewritten=False,
            )
        except ApplePortalError as exc:
            if not is_free or exc.result_code not in {9401, 9100, 9120}:
                raise
            # Free account collision: rewrite bundle ID cleanly to a personal unique ID
            data = self._request(
                "addAppId.action",
                {
                    "teamId": team_id,
                    "identifier": alt_bundle_id,
                    "name": f"wto {clean_name}"[:50],
                },
            )
            app_obj = data.get("appId") or {}
            return AppIdRecord(
                app_id_id=str(app_obj.get("appIdId") or ""),
                requested_bundle_id=bundle_id,
                effective_bundle_id=alt_bundle_id,
                name=clean_name,
                rewritten=True,
            )

    def list_development_certs(self, team_id: str) -> list[dict[str, Any]]:
        data = self._request("listAllDevelopmentCerts.action", {"teamId": team_id})
        certs = data.get("certificates") or []
        return [c for c in certs if isinstance(c, dict)]

    def ensure_development_certificate(
        self,
        team_id: str,
        common_name: str = "winToIOSFlutter Dev",
        *,
        certs_root: Path | None = None,
        p12_password: str = "wintoios",
    ) -> tuple[Path, Path, Path]:
        """Return `(key_pem, cert_pem, p12_path)` from cache or mint a fresh 7-day cert."""
        team_dir = (certs_root or get_certs_dir()) / team_id
        team_dir.mkdir(parents=True, exist_ok=True)
        key_path = team_dir / "dev_key.pem"
        cert_path = team_dir / "dev_cert.pem"
        p12_path = team_dir / "dev_cert.p12"

        if key_path.is_file() and cert_path.is_file() and p12_path.is_file():
            try:
                cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
                if cert.not_valid_after_utc > datetime.now(timezone.utc) + timedelta(hours=6):
                    return key_path, cert_path, p12_path
            except Exception:
                pass

        private_key, csr_pem = generate_key_and_csr(common_name=common_name)
        csr_str = csr_pem.decode("utf-8")
        submit_resp = self._request(
            "submitDevelopmentCSR.action",
            {
                "teamId": team_id,
                "csrContent": csr_str,
            },
        )

        cert_der: bytes | None = None
        cert_request = submit_resp.get("certRequest") or {}
        if isinstance(cert_request, dict) and isinstance(cert_request.get("certContent"), (bytes, bytearray)):
            cert_der = bytes(cert_request["certContent"])

        if cert_der is None:
            public_der = private_key.public_key().public_bytes(
                serialization.Encoding.DER,
                serialization.PublicFormat.SubjectPublicKeyInfo,
            )
            for item in self.list_development_certs(team_id):
                raw_content = item.get("certContent")
                if not isinstance(raw_content, (bytes, bytearray)):
                    continue
                candidate = x509.load_der_x509_certificate(bytes(raw_content))
                cand_pub = candidate.public_key().public_bytes(
                    serialization.Encoding.DER,
                    serialization.PublicFormat.SubjectPublicKeyInfo,
                )
                if cand_pub == public_der:
                    cert_der = bytes(raw_content)
                    break

        if cert_der is None:
            raise ApplePortalError(
                "Submitted CSR, but Apple Portal did not return a matching certificate."
            )

        save_certificate_bundle(
            private_key=private_key,
            cert_der=cert_der,
            key_pem_path=key_path,
            cert_pem_path=cert_path,
            p12_path=p12_path,
            p12_password=p12_password,
        )
        (team_dir / "cert_meta.json").write_text(
            json.dumps(
                {
                    "team_id": team_id,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        return key_path, cert_path, p12_path

    def download_provisioning_profile(
        self,
        team_id: str,
        app_id: AppIdRecord,
        udid: str,
        *,
        profiles_root: Path | None = None,
        force_refresh: bool = False,
    ) -> Path:
        """Fetch and cache the `.mobileprovision` file in `%LOCALAPPDATA%\\winToIOSFlutter\\profiles`."""
        from wintoios.signer.mobileprovision import parse_mobileprovision

        profiles_dir = profiles_root or get_profiles_dir()
        profiles_dir.mkdir(parents=True, exist_ok=True)
        safe_bid = re.sub(r"[^A-Za-z0-9._\-]", "_", app_id.effective_bundle_id)
        profile_path = profiles_dir / f"{team_id}_{safe_bid}.mobileprovision"

        if profile_path.is_file() and not force_refresh:
            try:
                parsed = parse_mobileprovision(profile_path)
                if not parsed.is_expired() and (not parsed.provisioned_devices or udid in parsed.provisioned_devices):
                    return profile_path
            except Exception:
                pass

        resp = self._request(
            "downloadTeamProvisioningProfile.action",
            {
                "teamId": team_id,
                "appIdId": app_id.app_id_id,
            },
        )
        prof_obj = resp.get("provisioningProfile") or {}
        encoded = prof_obj.get("encodedProfile")
        if not isinstance(encoded, (bytes, bytearray)):
            raise ApplePortalError(
                "Apple Developer Portal did not return `encodedProfile` bytes."
            )
        profile_path.write_bytes(bytes(encoded))
        return profile_path

    def ensure_free_provisioning(
        self,
        *,
        udid: str,
        device_name: str,
        bundle_id: str,
        app_name: str,
        team_id: str | None = None,
        p12_password: str = "wintoios",
    ) -> ProvisioningBundle:
        """Complete end-to-end free Apple ID provisioning (Team -> Device -> App ID -> Cert -> Profile)."""
        teams = self.list_teams()
        team = next((t for t in teams if t.team_id == team_id), teams[0])
        device = self.ensure_device(team.team_id, udid, device_name=device_name)
        app_id = self.ensure_app_id(
            team.team_id,
            bundle_id,
            app_name,
            is_free=team.is_free,
        )
        key_pem, cert_pem, p12_path = self.ensure_development_certificate(
            team.team_id,
            p12_password=p12_password,
        )
        profile_path = self.download_provisioning_profile(
            team.team_id,
            app_id,
            udid,
        )
        return ProvisioningBundle(
            team=team,
            device=device,
            app_id=app_id,
            key_pem_path=key_pem,
            cert_pem_path=cert_pem,
            p12_path=p12_path,
            p12_password=p12_password,
            mobileprovision_path=profile_path,
        )
