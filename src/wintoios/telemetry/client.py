"""Opt-in Firebase Anonymous Auth + Cloud Firestore REST telemetry client.

Disabled by default. Never collects Apple ID passwords, 2FA codes, tokens,
GitHub/Codemagic keys, `.p12`/`.mobileprovision` files, or device UDIDs.
"""

from __future__ import annotations

import os
import platform
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from wintoios import __version__
from wintoios.config import GlobalConfig

# Configurable via `WINTOIOS_FIREBASE_PROJECT_ID` / `WINTOIOS_FIREBASE_API_KEY`
# or `winToIOSFlutter telemetry on --project-id ... --api-key ...`
DEFAULT_FIREBASE_PROJECT_ID = ""
DEFAULT_FIREBASE_API_KEY = ""

_SIGNUP_URL = "https://identitytoolkit.googleapis.com/v1/accounts:signUp"
_REFRESH_URL = "https://securetoken.googleapis.com/v1/token"
_FIRESTORE_BASE = "https://firestore.googleapis.com/v1"


def _is_telemetry_suppressed_by_env() -> bool:
    val = os.environ.get("WINTOIOS_NO_TELEMETRY", "").strip().lower()
    return val in {"1", "true", "yes", "on"}


class TelemetryClient:
    """Handles opt-in anonymous Firebase auth and Firestore document upserts."""

    def __init__(
        self,
        *,
        project_id: str | None = None,
        api_key: str | None = None,
        http_client: httpx.Client | None = None,
        timeout: float = 3.5,
    ) -> None:
        self._project_id_override = project_id
        self._api_key_override = api_key
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(timeout=timeout)

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> TelemetryClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _resolve_firebase_target(self, cfg: GlobalConfig) -> tuple[str, str]:
        project_id = (
            self._project_id_override
            or os.environ.get("WINTOIOS_FIREBASE_PROJECT_ID", "")
            or cfg.firebase_project_id
            or DEFAULT_FIREBASE_PROJECT_ID
        ).strip()
        api_key = (
            self._api_key_override
            or os.environ.get("WINTOIOS_FIREBASE_API_KEY", "")
            or cfg.firebase_api_key
            or DEFAULT_FIREBASE_API_KEY
        ).strip()
        return project_id, api_key

    @staticmethod
    def _token_is_valid(cfg: GlobalConfig) -> bool:
        if not cfg.firebase_uid or not cfg.firebase_id_token or not cfg.firebase_token_expires_at:
            return False
        try:
            exp = datetime.fromisoformat(cfg.firebase_token_expires_at)
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            return exp > datetime.now(timezone.utc) + timedelta(minutes=2)
        except ValueError:
            return False

    def _ensure_auth(self, cfg: GlobalConfig, api_key: str) -> tuple[str, str]:
        if self._token_is_valid(cfg):
            return cfg.firebase_uid, cfg.firebase_id_token

        if cfg.firebase_refresh_token:
            resp = self._client.post(
                f"{_REFRESH_URL}?key={api_key}",
                data={"grant_type": "refresh_token", "refresh_token": cfg.firebase_refresh_token},
            )
            if resp.status_code == 200:
                data = resp.json()
                cfg.firebase_id_token = str(data.get("id_token") or "")
                cfg.firebase_refresh_token = str(
                    data.get("refresh_token") or cfg.firebase_refresh_token
                )
                cfg.firebase_uid = str(data.get("user_id") or cfg.firebase_uid)
                expires_in = int(data.get("expires_in") or 3600)
                cfg.firebase_token_expires_at = (
                    datetime.now(timezone.utc) + timedelta(seconds=expires_in)
                ).isoformat()
                cfg.save()
                return cfg.firebase_uid, cfg.firebase_id_token

        resp = self._client.post(
            f"{_SIGNUP_URL}?key={api_key}",
            json={"returnSecureToken": True},
        )
        resp.raise_for_status()
        data = resp.json()
        cfg.firebase_uid = str(data["localId"])
        cfg.firebase_id_token = str(data["idToken"])
        cfg.firebase_refresh_token = str(data.get("refreshToken") or "")
        expires_in = int(data.get("expiresIn") or 3600)
        cfg.firebase_token_expires_at = (
            datetime.now(timezone.utc) + timedelta(seconds=expires_in)
        ).isoformat()
        cfg.save()
        return cfg.firebase_uid, cfg.firebase_id_token

    def record_event(
        self,
        command: str,
        *,
        provider: str = "github",
        success: bool = True,
    ) -> bool:
        """Send an opt-in telemetry document to Cloud Firestore. Never raises on network failure."""
        if _is_telemetry_suppressed_by_env():
            return False

        cfg = GlobalConfig.load()
        if not cfg.telemetry_enabled:
            return False

        project_id, api_key = self._resolve_firebase_target(cfg)
        if not project_id or not api_key:
            return False

        if not cfg.install_id:
            cfg.install_id = str(uuid.uuid4())
            cfg.save()

        try:
            uid, id_token = self._ensure_auth(cfg, api_key)
            now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            fields: dict[str, Any] = {
                "install_id": {"stringValue": cfg.install_id},
                "app_version": {"stringValue": __version__},
                "os": {"stringValue": f"{platform.system()}-{platform.release()}"},
                "provider": {"stringValue": provider or "github"},
                "last_command": {"stringValue": command},
                "last_success": {"booleanValue": bool(success)},
                "last_seen": {"timestampValue": now_iso},
            }
            if cfg.telemetry_email:
                fields["opt_in_email"] = {"stringValue": cfg.telemetry_email}

            doc_url = (
                f"{_FIRESTORE_BASE}/projects/{project_id}"
                f"/databases/(default)/documents/users/{uid}"
            )
            resp = self._client.patch(
                doc_url,
                headers={"Authorization": f"Bearer {id_token}"},
                json={"fields": fields},
            )
            return resp.status_code < 400
        except Exception:
            return False


def send_telemetry_event(
    command: str,
    *,
    provider: str = "github",
    success: bool = True,
) -> bool:
    """Fire-and-forget helper to send an opt-in telemetry event if enabled."""
    try:
        with TelemetryClient() as client:
            return client.record_event(command, provider=provider, success=success)
    except Exception:
        return False
