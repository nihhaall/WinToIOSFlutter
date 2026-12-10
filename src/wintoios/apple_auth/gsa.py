"""Apple GrandSlam (GSA) authentication client with 2FA support."""

from __future__ import annotations

import base64
import json
import plistlib
import ssl
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from importlib import resources
from pathlib import Path
from typing import Any

import httpx

from wintoios.apple_auth.anisette import AnisetteClient, AnisetteData
from wintoios.apple_auth.srp import AppleSRPClient
from wintoios.config import get_accounts_dir

GSA_ENDPOINT = "https://gsa.apple.com/grandslam/GsService2"
TRUSTED_DEVICE_2FA_URL = "https://gsa.apple.com/auth/verify/trusteddevice"
XCODE_APP_INFO = "com.apple.gs.xcode.auth"
GSA_USER_AGENT = "akd/1.0 CFNetwork/1404.0.5 Darwin/22.3.0"


def create_apple_ssl_context() -> ssl.SSLContext:
    """Return an SSLContext trusting standard CAs plus Apple's official Root CA."""
    try:
        import certifi

        ctx = ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        ctx = ssl.create_default_context()
    try:
        pem = (
            resources.files("wintoios.apple_auth")
            .joinpath("certs/AppleRootCA.pem")
            .read_text(encoding="utf-8")
        )
        ctx.load_verify_locations(cadata=pem)
    except Exception:
        pass
    return ctx


class AppleAuthError(RuntimeError):
    """Raised when Apple ID GrandSlam authentication fails."""

    def __init__(self, message: str, error_code: int | None = None) -> None:
        super().__init__(message)
        self.error_code = error_code


class TwoFactorRequiredError(AppleAuthError):
    """Raised when 2FA is required and no code callback was provided."""


@dataclass(slots=True)
class GSASession:
    """Authenticated Apple ID session tokens (password is never stored)."""

    apple_id: str
    adsid: str
    xcode_gs_token: str
    idms_token: str = ""
    expires_at: str = ""

    def is_valid(self) -> bool:
        if not self.adsid or not self.xcode_gs_token:
            return False
        if not self.expires_at:
            return True
        try:
            exp = datetime.fromisoformat(self.expires_at)
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            return exp > datetime.now(timezone.utc) + timedelta(minutes=5)
        except ValueError:
            return True

    def save(self, path: Path | None = None) -> Path:
        target = path or (get_accounts_dir() / "gsa_session.json")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(asdict(self), indent=2) + "\n", encoding="utf-8")
        return target

    @classmethod
    def load(cls, apple_id: str | None = None, path: Path | None = None) -> GSASession | None:
        target = path or (get_accounts_dir() / "gsa_session.json")
        if not target.is_file():
            return None
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return None
        session = cls(
            apple_id=str(raw.get("apple_id", "")),
            adsid=str(raw.get("adsid", "")),
            xcode_gs_token=str(raw.get("xcode_gs_token", "")),
            idms_token=str(raw.get("idms_token", "")),
            expires_at=str(raw.get("expires_at", "")),
        )
        if apple_id and session.apple_id.lower() != apple_id.strip().lower():
            return None
        return session if session.is_valid() else None


class AppleGSAClient:
    """Authenticates an Apple ID against `gsa.apple.com/grandslam/GsService2`."""

    def __init__(
        self,
        anisette: AnisetteClient,
        *,
        http_client: httpx.Client | None = None,
        endpoint: str = GSA_ENDPOINT,
        timeout: float = 30.0,
    ) -> None:
        self.anisette = anisette
        self.endpoint = endpoint
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(
            timeout=timeout, verify=create_apple_ssl_context()
        )

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> AppleGSAClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    @staticmethod
    def _build_plist_request(request_body: dict[str, Any]) -> bytes:
        envelope = {
            "Header": {"Version": "1.0.1"},
            "Request": request_body,
        }
        return plistlib.dumps(envelope, fmt=plistlib.FMT_XML)

    def _post_gsa(
        self,
        request_body: dict[str, Any],
        anisette_data: AnisetteData,
        *,
        extra_headers: dict[str, str] | None = None,
        url: str | None = None,
    ) -> dict[str, Any]:
        headers = {
            "Content-Type": "text/x-xml-plist",
            "Accept": "*/*",
            "User-Agent": GSA_USER_AGENT,
            "X-Apple-App-Info": XCODE_APP_INFO,
            **anisette_data.to_headers(),
        }
        if extra_headers:
            headers.update(extra_headers)
        body = self._build_plist_request(request_body)
        resp = self._client.post(url or self.endpoint, content=body, headers=headers)
        resp.raise_for_status()
        parsed = plistlib.loads(resp.content)
        if not isinstance(parsed, dict):
            raise AppleAuthError("Invalid plist response from Apple GSA.")
        response = parsed.get("Response")
        if not isinstance(response, dict):
            raise AppleAuthError("Missing `Response` block in Apple GSA plist.")
        status = response.get("Status") or {}
        if isinstance(status, dict):
            ec = int(status.get("ec", 0))
            if ec != 0:
                em = str(status.get("em") or "Unknown Apple GSA error")
                raise AppleAuthError(f"Apple ID auth error ({ec}): {em}", error_code=ec)
        return response

    def _handle_trusted_device_2fa(
        self,
        adsid: str,
        idms_token: str,
        anisette_data: AnisetteData,
        code_prompt: Callable[[], str],
    ) -> None:
        identity_token = base64.b64encode(f"{adsid}:{idms_token}".encode("utf-8")).decode("ascii")
        headers = {
            "Authorization": f"Basic {identity_token}",
            "X-Apple-Identity-Session-Code": "",
            "Accept": "application/x-plist, text/x-xml-plist, */*",
            "User-Agent": GSA_USER_AGENT,
            **anisette_data.to_headers(),
        }
        # Request 2FA push to trusted Apple devices
        push_resp = self._client.get(TRUSTED_DEVICE_2FA_URL, headers=headers)
        if push_resp.status_code >= 400:
            raise AppleAuthError(
                f"Failed to initiate Apple 2FA prompt (HTTP {push_resp.status_code})."
            )

        code = code_prompt().strip().replace(" ", "").replace("-", "")
        if not code:
            raise AppleAuthError("2FA verification code cannot be empty.")

        validate_headers = {
            **headers,
            "security-code": code,
            "X-Apple-Identity-Session-Code": code,
        }
        val_resp = self._client.get(
            f"{TRUSTED_DEVICE_2FA_URL}/securitycode",
            headers=validate_headers,
        )
        if val_resp.status_code >= 400:
            raise AppleAuthError(
                f"2FA code verification failed (HTTP {val_resp.status_code}). Check the 6-digit code."
            )
        if val_resp.content:
            try:
                parsed = plistlib.loads(val_resp.content)
                status = parsed.get("Status", {}) if isinstance(parsed, dict) else {}
                ec = int(status.get("ec", 0)) if isinstance(status, dict) else 0
                if ec != 0:
                    raise AppleAuthError(
                        f"2FA rejected ({ec}): {status.get('em', 'Invalid code')}",
                        error_code=ec,
                    )
            except plistlib.InvalidFileException:
                pass

    def _fetch_xcode_token(
        self,
        srp_client: AppleSRPClient,
        adsid: str,
        idms_token: str,
        anisette_data: AnisetteData,
    ) -> tuple[str, str]:
        checksum = srp_client.make_app_token_checksum(adsid, XCODE_APP_INFO)
        resp = self._post_gsa(
            {
                "o": "apptokens",
                "u": adsid,
                "app": [XCODE_APP_INFO],
                "t": idms_token,
                "c": checksum,
                "cpd": anisette_data.to_cpd(),
            },
            anisette_data,
        )
        encrypted_t = resp.get("et")
        if isinstance(encrypted_t, bytes):
            decrypted = srp_client.decrypt_spd(encrypted_t)
        else:
            decrypted = resp

        tokens_map = decrypted.get("t") or {}
        if isinstance(tokens_map, dict) and XCODE_APP_INFO in tokens_map:
            entry = tokens_map[XCODE_APP_INFO]
            token = str(entry.get("token") or "")
            expiry_raw = entry.get("expiry")
            expires_at = (
                expiry_raw.isoformat()
                if isinstance(expiry_raw, datetime)
                else str(expiry_raw or "")
            )
            if token:
                return token, expires_at
        raise AppleAuthError("Apple GSA did not return a `com.apple.gs.xcode.auth` token.")

    def authenticate(
        self,
        apple_id: str,
        password: str,
        *,
        two_factor_callback: Callable[[], str] | None = None,
        save_session: bool = True,
    ) -> GSASession:
        """Execute full SRP-6a + optional 2FA authentication against Apple GSA."""
        normalized_user = apple_id.strip().lower()
        anisette_data = self.anisette.get_data()
        srp_client = AppleSRPClient(normalized_user, password)
        A2k = srp_client.start_authentication()

        init_resp = self._post_gsa(
            {
                "A2k": A2k,
                "ps": ["s2k", "s2k_fo"],
                "u": normalized_user,
                "o": "init",
                "cpd": anisette_data.to_cpd(),
            },
            anisette_data,
        )

        protocol = str(init_resp.get("sp") or "s2k")
        salt = init_resp.get("s")
        server_B = init_resp.get("B")
        iterations = int(init_resp.get("i") or 0)
        challenge_token = init_resp.get("c")

        if not isinstance(salt, (bytes, bytearray)) or not isinstance(server_B, (bytes, bytearray)):
            raise AppleAuthError("Apple GSA init response missing salt `s` or server key `B`.")

        M1 = srp_client.process_challenge(bytes(salt), bytes(server_B), iterations, protocol)

        complete_resp = self._post_gsa(
            {
                "M1": M1,
                "c": challenge_token,
                "u": normalized_user,
                "o": "complete",
                "cpd": anisette_data.to_cpd(),
            },
            anisette_data,
        )

        server_M2 = complete_resp.get("M2")
        if isinstance(server_M2, (bytes, bytearray)):
            srp_client.verify_server_proof(bytes(server_M2))

        encrypted_spd = complete_resp.get("spd")
        if not isinstance(encrypted_spd, (bytes, bytearray)):
            raise AppleAuthError("Apple GSA complete response missing encrypted `spd`.")

        spd = srp_client.decrypt_spd(bytes(encrypted_spd))
        adsid = str(spd.get("adsid") or "")
        idms_token = str(spd.get("GsIdmsToken") or spd.get("sk") or "")
        if not adsid:
            raise AppleAuthError("Decrypted SPD missing `adsid`.")

        status = complete_resp.get("Status") or {}
        auth_type = str(status.get("au") or "") if isinstance(status, dict) else ""

        if auth_type in {"trustedDeviceSecondaryAuth", "secondaryAuth"}:
            if two_factor_callback is None:
                raise TwoFactorRequiredError(
                    "Apple ID 2FA verification is required. Provide a 2FA code callback."
                )
            self._handle_trusted_device_2fa(adsid, idms_token, anisette_data, two_factor_callback)
            xcode_token, expires_at = self._fetch_xcode_token(
                srp_client, adsid, idms_token, self.anisette.get_data()
            )
        else:
            tokens_map = spd.get("t") or {}
            entry = tokens_map.get(XCODE_APP_INFO) if isinstance(tokens_map, dict) else None
            if isinstance(entry, dict) and entry.get("token"):
                xcode_token = str(entry["token"])
                expiry_raw = entry.get("expiry")
                expires_at = (
                    expiry_raw.isoformat()
                    if isinstance(expiry_raw, datetime)
                    else str(expiry_raw or "")
                )
            else:
                xcode_token, expires_at = self._fetch_xcode_token(
                    srp_client, adsid, idms_token, anisette_data
                )

        if not expires_at:
            expires_at = (datetime.now(timezone.utc) + timedelta(hours=8)).isoformat()

        session = GSASession(
            apple_id=normalized_user,
            adsid=adsid,
            xcode_gs_token=xcode_token,
            idms_token=idms_token,
            expires_at=expires_at,
        )
        if save_session:
            session.save()
        return session
