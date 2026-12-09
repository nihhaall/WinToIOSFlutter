"""Unit tests for opt-in Firebase Auth + Cloud Firestore telemetry."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from wintoios.cli.app import app
from wintoios.config import GlobalConfig
from wintoios.telemetry.client import TelemetryClient


def test_telemetry_disabled_by_default_makes_zero_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WINTOIOS_HOME", str(tmp_path))
    called: list[str] = []

    client = httpx.Client(
        transport=httpx.MockTransport(lambda req: (called.append(str(req.url)), httpx.Response(200))[1])
    )
    with TelemetryClient(project_id="proj-1", api_key="key-1", http_client=client) as tc:
        assert tc.record_event("doctor") is False
    assert called == []


def test_telemetry_opt_in_signs_up_anonymously_and_writes_safe_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WINTOIOS_HOME", str(tmp_path))
    monkeypatch.delenv("WINTOIOS_NO_TELEMETRY", raising=False)

    cfg = GlobalConfig(
        telemetry_enabled=True,
        install_id="11111111-2222-3333-4444-555555555555",
        telemetry_email="optin@example.com",
        apple_id="private-apple-id@icloud.com",  # MUST NEVER be sent!
    )
    cfg.save()

    requests_seen: list[tuple[str, str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "accounts:signUp" in str(request.url):
            requests_seen.append(("signup", str(request.url), json.loads(request.content)))
            return httpx.Response(
                200,
                json={"localId": "uid-abc", "idToken": "tok-123", "refreshToken": "ref-1", "expiresIn": "3600"},
            )
        if "firestore.googleapis.com" in str(request.url):
            assert request.headers["Authorization"] == "Bearer tok-123"
            body = json.loads(request.content)
            requests_seen.append(("firestore", str(request.url), body))
            return httpx.Response(200, json={"name": "users/uid-abc"})
        return httpx.Response(404)

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    with TelemetryClient(project_id="proj-1", api_key="key-1", http_client=http_client) as tc:
        ok = tc.record_event("run:fast", provider="codemagic", success=True)

    assert ok is True
    assert [r[0] for r in requests_seen] == ["signup", "firestore"]
    fields = requests_seen[1][2]["fields"]
    assert fields["install_id"]["stringValue"] == "11111111-2222-3333-4444-555555555555"
    assert fields["provider"]["stringValue"] == "codemagic"
    assert fields["last_command"]["stringValue"] == "run:fast"
    assert fields["opt_in_email"]["stringValue"] == "optin@example.com"
    assert "private-apple-id@icloud.com" not in json.dumps(fields)


def test_telemetry_env_override_suppresses_and_refresh_works(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WINTOIOS_HOME", str(tmp_path))

    cfg = GlobalConfig(
        telemetry_enabled=True,
        install_id="uuid-1",
        firebase_uid="uid-1",
        firebase_id_token="expired-tok",
        firebase_refresh_token="ref-xyz",
        firebase_token_expires_at=(datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat(),
    )
    cfg.save()

    monkeypatch.setenv("WINTOIOS_NO_TELEMETRY", "1")
    with TelemetryClient(project_id="proj-1", api_key="key-1") as tc:
        assert tc.record_event("doctor") is False

    monkeypatch.delenv("WINTOIOS_NO_TELEMETRY")
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        calls.append(url)
        if "securetoken.googleapis.com" in url:
            return httpx.Response(
                200,
                json={"id_token": "fresh-tok", "refresh_token": "ref-2", "user_id": "uid-1", "expires_in": "3600"},
            )
        if "firestore.googleapis.com" in url:
            assert request.headers["Authorization"] == "Bearer fresh-tok"
            return httpx.Response(200, json={})
        return httpx.Response(500)

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    with TelemetryClient(project_id="proj-1", api_key="key-1", http_client=http_client) as tc:
        assert tc.record_event("doctor") is True
    assert len(calls) == 2


def test_cli_telemetry_on_status_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WINTOIOS_HOME", str(tmp_path))
    runner = CliRunner()

    res_on = runner.invoke(
        app,
        [
            "telemetry",
            "on",
            "--project-id",
            "my-proj",
            "--api-key",
            "my-key",
            "--email",
            "dev@example.com",
        ],
    )
    assert res_on.exit_code == 0, res_on.stdout
    assert "Opt-in telemetry enabled" in res_on.stdout

    res_status = runner.invoke(app, ["telemetry", "status"])
    assert res_status.exit_code == 0
    assert "enabled (opt-in)" in res_status.stdout
    assert "my-proj" in res_status.stdout

    res_off = runner.invoke(app, ["telemetry", "off"])
    assert res_off.exit_code == 0
    assert GlobalConfig.load().telemetry_enabled is False
