"""Unit tests for Apple SRP-6a (`s2k`/`s2k_fo`), Anisette v3, GSA 2FA, and QH65B2 Portal."""

from __future__ import annotations

import hashlib
import hmac
import plistlib
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, padding as sym_padding, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.x509.oid import NameOID

from wintoios.apple_auth.anisette import AnisetteClient
from wintoios.apple_auth.gsa import AppleGSAClient, TwoFactorRequiredError
from wintoios.apple_auth.portal import AppleDeveloperPortalClient, build_free_bundle_id
from wintoios.apple_auth.srp import (
    SRP_G,
    SRP_N,
    AppleSRPClient,
    _int_to_bytes,
    _pad_n,
    compute_apple_x,
    compute_srp_multiplier_k,
    derive_apple_password_key,
)


def _encrypt_spd(session_key: bytes, spd_dict: dict) -> bytes:
    key = hmac.new(session_key, b"extra data key:", hashlib.sha256).digest()
    iv = hmac.new(session_key, b"extra data iv:", hashlib.sha256).digest()[:16]
    plain = plistlib.dumps(spd_dict, fmt=plistlib.FMT_XML)
    padder = sym_padding.PKCS7(128).padder()
    padded = padder.update(plain) + padder.finalize()
    cipher = Cipher(algorithms.AES(key), modes.CBC(iv))
    enc = cipher.encryptor()
    return enc.update(padded) + enc.finalize()


def _make_signed_cert_der(csr_pem: str, days_valid: int = 7) -> bytes:
    csr = x509.load_pem_x509_csr(csr_pem.encode("utf-8"))
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(csr.subject)
        .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Apple Dev CA")]))
        .public_key(csr.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=days_valid))
        .sign(ca_key, hashes.SHA256())
    )
    return cert.public_bytes(serialization.Encoding.DER)


def _make_mobileprovision_bytes(
    *,
    team_id: str,
    bundle_id: str,
    udids: list[str],
    days_valid: int = 7,
) -> bytes:
    now = datetime.now(timezone.utc)
    payload = {
        "UUID": "11111111-2222-3333-4444-555555555555",
        "Name": f"iOS Team Provisioning Profile: {bundle_id}",
        "TeamIdentifier": [team_id],
        "TeamName": "Test Free Team",
        "ProvisionedDevices": udids,
        "CreationDate": now,
        "ExpirationDate": now + timedelta(days=days_valid),
        "Entitlements": {
            "application-identifier": f"{team_id}.{bundle_id}",
            "com.apple.developer.team-identifier": team_id,
            "get-task-allow": True,
        },
    }
    return b"CMS_HEADER" + plistlib.dumps(payload, fmt=plistlib.FMT_XML) + b"CMS_FOOTER"


class _FakeSRPServer:
    """RFC 5054 + Apple GSA server simulator to verify exact SRP crypto math."""

    def __init__(self, username: str, password: str, protocol: str) -> None:
        self.username = username.strip().lower()
        self.protocol = protocol
        self.salt = secrets.token_bytes(16)
        self.iterations = 20000
        p_key = derive_apple_password_key(password, self.salt, self.iterations, protocol)
        x = compute_apple_x(self.salt, p_key)
        self.v = pow(SRP_G, x, SRP_N)
        self.b = secrets.randbelow(SRP_N - 2) + 1
        k = compute_srp_multiplier_k()
        self.B = (k * self.v + pow(SRP_G, self.b, SRP_N)) % SRP_N
        self.B_bytes = _pad_n(self.B)
        self.session_key: bytes | None = None

    def verify_m1(self, A_bytes: bytes, client_m1: bytes) -> bytes:
        A = int.from_bytes(A_bytes, "big")
        u = int.from_bytes(hashlib.sha256(_pad_n(A) + _pad_n(self.B)).digest(), "big")
        S = pow((A * pow(self.v, u, SRP_N)) % SRP_N, self.b, SRP_N)
        K = hashlib.sha256(_pad_n(S)).digest()
        h_n = hashlib.sha256(_pad_n(SRP_N)).digest()
        h_g = hashlib.sha256(_pad_n(SRP_G)).digest()
        xor_ng = bytes(a ^ b for a, b in zip(h_n, h_g))
        h_i = hashlib.sha256(self.username.encode("utf-8")).digest()
        expected_m1 = hashlib.sha256(
            xor_ng + h_i + self.salt + _int_to_bytes(A) + _int_to_bytes(self.B) + K
        ).digest()
        assert hmac.compare_digest(expected_m1, client_m1)
        self.session_key = K
        return hashlib.sha256(_int_to_bytes(A) + client_m1 + K).digest()


@pytest.mark.parametrize("protocol", ["s2k", "s2k_fo"])
def test_apple_srp_roundtrip_and_spd_decryption(protocol: str) -> None:
    server = _FakeSRPServer("Dev@Example.com", "Sup3rSecret!", protocol)
    client = AppleSRPClient("Dev@Example.com", "Sup3rSecret!")
    A_bytes = client.start_authentication()
    m1 = client.process_challenge(server.salt, server.B_bytes, server.iterations, protocol)
    m2 = server.verify_m1(A_bytes, m1)
    client.verify_server_proof(m2)
    assert client.session_key == server.session_key

    encrypted = _encrypt_spd(server.session_key, {"adsid": "001122-test", "GsIdmsToken": "tok"})
    decrypted = client.decrypt_spd(encrypted)
    assert decrypted["adsid"] == "001122-test"
    assert decrypted["GsIdmsToken"] == "tok"


def test_anisette_v3_session_flow(tmp_path: Path) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url.path}")
        if request.url.path == "/":
            return httpx.Response(200, json={"protocol": "v3"})
        if request.url.path == "/start":
            return httpx.Response(200, json={"session": "s1"})
        if request.url.path == "/v3/get_headers":
            return httpx.Response(
                200,
                json={
                    "X-Apple-I-MD": "OTP_B64==",
                    "X-Apple-I-MD-M": "MID_B64==",
                    "X-Apple-I-MD-RINFO": "17106176",
                    "adi_pb": "NEW_ADI_STATE",
                },
            )
        if request.url.path == "/end":
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404)

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    state_file = tmp_path / "anisette.json"
    with AnisetteClient("http://anisette.local", state_path=state_file, http_client=http_client) as ani:
        data = ani.get_data()

    assert data.one_time_password == "OTP_B64=="
    assert data.machine_id == "MID_B64=="
    assert "POST /start" in calls
    assert "POST /v3/get_headers" in calls
    assert "POST /end" in calls
    assert "NEW_ADI_STATE" in state_file.read_text(encoding="utf-8")


def test_gsa_authenticate_with_2fa_and_mock_responses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WINTOIOS_HOME", str(tmp_path))
    server = _FakeSRPServer("user@example.com", "pw123", "s2k_fo")
    state: dict[str, bytes] = {}
    two_fa_submitted: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "anisette.local":
            return httpx.Response(200, json={"X-Apple-I-MD": "otp", "X-Apple-I-MD-M": "mid"})
        if request.url.path == "/auth/verify/trusteddevice":
            return httpx.Response(200, content=b"")
        if request.url.path == "/auth/verify/trusteddevice/securitycode":
            two_fa_submitted.append(request.headers["security-code"])
            return httpx.Response(200, content=plistlib.dumps({"Status": {"ec": 0}}))

        body = plistlib.loads(request.content)["Request"]
        op = body["o"]
        if op == "init":
            state["A"] = body["A2k"]
            return httpx.Response(
                200,
                content=plistlib.dumps(
                    {
                        "Response": {
                            "Status": {"ec": 0},
                            "sp": "s2k_fo",
                            "s": server.salt,
                            "i": server.iterations,
                            "B": server.B_bytes,
                            "c": "cookie-1",
                        }
                    }
                ),
            )
        if op == "complete":
            m2 = server.verify_m1(state["A"], body["M1"])
            spd = _encrypt_spd(
                server.session_key,
                {"adsid": "ADSID-999", "GsIdmsToken": "IDMS-XYZ"},
            )
            return httpx.Response(
                200,
                content=plistlib.dumps(
                    {
                        "Response": {
                            "Status": {"ec": 0, "au": "trustedDeviceSecondaryAuth"},
                            "M2": m2,
                            "spd": spd,
                        }
                    }
                ),
            )
        if op == "apptokens":
            et = _encrypt_spd(
                server.session_key,
                {
                    "t": {
                        "com.apple.gs.xcode.auth": {
                            "token": "GS-XCODE-TOKEN-123",
                            "expiry": datetime.now(timezone.utc) + timedelta(hours=8),
                        }
                    }
                },
            )
            return httpx.Response(
                200,
                content=plistlib.dumps({"Response": {"Status": {"ec": 0}, "et": et}}),
            )
        raise AssertionError(f"Unexpected op: {op}")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    ani = AnisetteClient("http://anisette.local", http_client=client)
    gsa = AppleGSAClient(ani, http_client=client)

    with pytest.raises(TwoFactorRequiredError):
        gsa.authenticate("user@example.com", "pw123", two_factor_callback=None, save_session=False)

    session = gsa.authenticate(
        "user@example.com",
        "pw123",
        two_factor_callback=lambda: "654-321",
        save_session=True,
    )
    assert two_fa_submitted == ["654321"]
    assert session.adsid == "ADSID-999"
    assert session.xcode_gs_token == "GS-XCODE-TOKEN-123"


def test_portal_free_provisioning_rewrites_taken_bundle_id_and_caches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WINTOIOS_HOME", str(tmp_path))
    team_id = "TEAMFREE01"
    udid = "00008120-0011223344556677"
    issued_cert: dict[str, bytes] = {}
    actions_called: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "anisette.local":
            return httpx.Response(200, json={"X-Apple-I-MD": "otp", "X-Apple-I-MD-M": "mid"})

        action = request.url.path.rsplit("/", 1)[-1]
        actions_called.append(action)
        body = plistlib.loads(request.content)

        if action == "listTeams.action":
            return httpx.Response(
                200,
                content=plistlib.dumps(
                    {
                        "resultCode": 0,
                        "teams": [{"teamId": team_id, "name": "Dev (Personal Team)", "type": "Free"}],
                    }
                ),
            )
        if action == "listDevices.action":
            return httpx.Response(200, content=plistlib.dumps({"resultCode": 0, "devices": []}))
        if action == "addDevice.action":
            return httpx.Response(
                200,
                content=plistlib.dumps(
                    {
                        "resultCode": 0,
                        "device": {
                            "deviceId": "DEV1",
                            "deviceNumber": body["deviceNumber"],
                            "name": body["name"],
                        },
                    }
                ),
            )
        if action == "listAppIds.action":
            return httpx.Response(200, content=plistlib.dumps({"resultCode": 0, "appIds": []}))
        if action == "addAppId.action":
            if body["identifier"] == "com.example.demo":
                return httpx.Response(
                    200,
                    content=plistlib.dumps(
                        {
                            "resultCode": 9401,
                            "userString": "An App ID with Identifier 'com.example.demo' is not available.",
                        }
                    ),
                )
            return httpx.Response(
                200,
                content=plistlib.dumps(
                    {
                        "resultCode": 0,
                        "appId": {"appIdId": "APPID99", "identifier": body["identifier"]},
                    }
                ),
            )
        if action == "submitDevelopmentCSR.action":
            issued_cert["der"] = _make_signed_cert_der(body["csrContent"], days_valid=7)
            return httpx.Response(
                200,
                content=plistlib.dumps(
                    {"resultCode": 0, "certRequest": {"certContent": issued_cert["der"]}}
                ),
            )
        if action == "downloadTeamProvisioningProfile.action":
            alt_bid = build_free_bundle_id("com.example.demo", team_id)
            prof_bytes = _make_mobileprovision_bytes(team_id=team_id, bundle_id=alt_bid, udids=[udid])
            return httpx.Response(
                200,
                content=plistlib.dumps(
                    {"resultCode": 0, "provisioningProfile": {"encodedProfile": prof_bytes}}
                ),
            )
        raise AssertionError(f"Unexpected portal action: {action}")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    ani = AnisetteClient("http://anisette.local", http_client=client)
    from wintoios.apple_auth.gsa import GSASession

    session = GSASession(apple_id="u@example.com", adsid="A1", xcode_gs_token="T1")
    portal = AppleDeveloperPortalClient(session, ani, http_client=client)

    bundle = portal.ensure_free_provisioning(
        udid=udid,
        device_name="Nihal iPhone",
        bundle_id="com.example.demo",
        app_name="DemoApp",
    )

    assert bundle.app_id.rewritten is True
    assert bundle.app_id.effective_bundle_id == build_free_bundle_id("com.example.demo", team_id)
    assert bundle.p12_path.is_file()
    assert bundle.mobileprovision_path.is_file()
    assert "submitDevelopmentCSR.action" in actions_called

    # Calling again should reuse cached cert & mobileprovision without minting a second CSR
    actions_called.clear()
    bundle2 = portal.ensure_free_provisioning(
        udid=udid,
        device_name="Nihal iPhone",
        bundle_id=bundle.app_id.effective_bundle_id,
        app_name="DemoApp",
    )
    assert "submitDevelopmentCSR.action" not in actions_called
    assert "downloadTeamProvisioningProfile.action" not in actions_called
    assert bundle2.p12_path == bundle.p12_path


def test_apple_ssl_context_includes_apple_root_ca() -> None:
    from importlib import resources
    from wintoios.apple_auth.gsa import create_apple_ssl_context

    pem = resources.files("wintoios.apple_auth").joinpath("certs/AppleRootCA.pem").read_text(encoding="utf-8")
    assert "BEGIN CERTIFICATE" in pem
    ctx = create_apple_ssl_context()
    # cert_store_stats confirms CA certificates were loaded cleanly into the SSLContext
    assert ctx.cert_store_stats()["x509_ca"] >= 1


def test_resolve_working_anisette_url_falls_back_when_local_unavailable(monkeypatch) -> None:
    from wintoios.apple_auth.anisette import AnisetteError, resolve_working_anisette_url

    monkeypatch.setattr("wintoios.apple_auth.anisette._try_start_docker_anisette", lambda: False)

    class _FakeClient:
        def __init__(self, url: str, timeout: float = 5.0) -> None:
            self.url = url

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def get_data(self):
            if self.url == "https://ani3server.fly.dev":
                return object()
            raise AnisetteError(f"unreachable {self.url}")

    monkeypatch.setattr("wintoios.apple_auth.anisette.AnisetteClient", _FakeClient)

    # Declining fallback raises original AnisetteError
    try:
        resolve_working_anisette_url(
            "http://localhost:6969",
            confirm_public_fallback=lambda _msg: False,
            fallback_urls=("https://ani3server.fly.dev",),
        )
        assert False, "Expected AnisetteError when user declines fallback"
    except AnisetteError:
        pass

    # Accepting fallback resolves first working public Anisette v3 server
    resolved = resolve_working_anisette_url(
        "http://localhost:6969",
        confirm_public_fallback=lambda _msg: True,
        fallback_urls=("https://dead.invalid", "https://ani3server.fly.dev"),
    )
    assert resolved == "https://ani3server.fly.dev"


def test_anisette_normalizes_xcode_client_info_to_akd() -> None:
    data = AnisetteClient._parse_headers_payload(
        {
            "X-Apple-I-MD": "md",
            "X-Apple-I-MD-M": "mdm",
            "X-MMe-Client-Info": "<MacBookPro13,2> <macOS;13.1;22C65> <com.apple.AuthKit/1 (com.apple.dt.Xcode/3594.4.19)>",
        }
    )
    assert "com.apple.akd/1.0" in data.client_info
    assert "com.apple.dt.Xcode" not in data.client_info
    assert data.to_headers()["X-MMe-Client-Info"] == data.client_info


