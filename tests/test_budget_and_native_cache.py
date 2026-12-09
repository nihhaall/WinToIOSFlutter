"""Unit tests for native-change hashing, auto fast-run, quota tracking, and multi-provider CI."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from wintoios.cli.app import app
from wintoios.cli.pipeline import execute_run_pipeline
from wintoios.config import (
    ProjectConfig,
    check_native_changes,
    compute_native_hash,
    record_successful_build_state,
)
from wintoios.device_bridge.models import IOSDevice
from wintoios.github_builder.budget import (
    preflight_quota_check,
    record_build_usage,
)
from wintoios.github_builder.codemagic import CodemagicBuilder


def _make_flutter_project(root: Path) -> Path:
    (root / "lib").mkdir(parents=True)
    (root / "assets").mkdir(parents=True)
    (root / "ios" / "Runner.xcodeproj").mkdir(parents=True)
    (root / "ios" / "Runner").mkdir(parents=True)
    (root / "ios" / "Pods").mkdir(parents=True)
    (root / "pubspec.yaml").write_text("name: budget_app\n", encoding="utf-8")
    (root / "pubspec.lock").write_text("packages: {}\n", encoding="utf-8")
    (root / "lib" / "main.dart").write_text("void main() {}\n", encoding="utf-8")
    (root / "assets" / "logo.png").write_bytes(b"png1")
    (root / "ios" / "Runner" / "Info.plist").write_text("<plist/>", encoding="utf-8")
    (root / "ios" / "Runner.xcodeproj" / "project.pbxproj").write_text(
        'PRODUCT_BUNDLE_IDENTIFIER = "com.acme.budget";\n', encoding="utf-8"
    )
    ProjectConfig(
        project_name="budget_app",
        bundle_id="com.acme.budget",
        github_repo="acme/budget_app",
    ).save(root)
    return root


def test_native_hash_ignores_dart_and_pods_but_detects_native_edits(tmp_path: Path) -> None:
    proj = _make_flutter_project(tmp_path / "app")
    initial_hash = compute_native_hash(proj)
    record_successful_build_state(
        proj,
        native_hash=initial_hash,
        bundle_id="com.acme.budget",
        udid="UDID-1",
    )

    # Editing Dart files or generated ios/Pods should keep native_changed=False
    (proj / "lib" / "main.dart").write_text("void main() => print('dart edit');\n", encoding="utf-8")
    (proj / "ios" / "Pods" / "Pods.xcodeproj").write_text("pod noise", encoding="utf-8")
    st_dart = check_native_changes(proj, app_installed=True)
    assert st_dart.native_changed is False
    assert st_dart.can_auto_fast_run is True

    # If app is not installed on iPhone, auto fast-run must be False
    st_uninstalled = check_native_changes(proj, app_installed=False)
    assert st_uninstalled.can_auto_fast_run is False

    # Editing native files (ios/, pubspec.lock, assets/, wintoios.json) invalidates hash
    for path, content in (
        (proj / "ios" / "Runner" / "Info.plist", "<plist><dict/></plist>"),
        (proj / "pubspec.lock", "packages:\n  http:\n"),
        (proj / "assets" / "logo.png", b"png2"),
    ):
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")
        st_changed = check_native_changes(proj, app_installed=True)
        assert st_changed.native_changed is True
        assert st_changed.can_auto_fast_run is False
        record_successful_build_state(
            proj,
            native_hash=st_changed.current_hash,
            bundle_id="com.acme.budget",
            udid="UDID-1",
        )


def test_rebuild_prompts_and_switches_to_fast_run_when_declined(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = _make_flutter_project(tmp_path / "app")
    record_successful_build_state(
        proj,
        native_hash=compute_native_hash(proj),
        bundle_id="com.acme.budget",
        udid="UDID-1",
    )

    class _StubBridge:
        def select_device(self, udid=None):
            return IOSDevice("UDID-1", "iPhone", "iPhone16,1", "17.5")

        def is_app_installed(self, udid: str, bundle_id: str) -> bool:
            return True

        def ensure_ddi_mounted(self, udid: str):
            return None

    attached: list[bool] = []
    prompts: list[str] = []

    monkeypatch.setattr("wintoios.cli.pipeline.DeviceBridge", _StubBridge)
    monkeypatch.setattr(
        "wintoios.cli.pipeline.attach_and_debug",
        lambda **kw: (attached.append(kw["is_first_launch_after_install"]), 0)[1],
    )
    monkeypatch.setattr(
        "wintoios.cli.pipeline.GitHubActionsBuilder",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Should not run CI build when declined!")),
    )

    rc = execute_run_pipeline(
        mode="rebuild",
        project_root=proj,
        confirm_rebuild=lambda msg: (prompts.append(msg), False)[1],
    )
    assert rc == 0
    assert len(prompts) == 1
    assert "50–150 billed GitHub minutes" in prompts[0]
    assert attached == [False]  # Switched to Fast Run


def test_quota_tracking_warnings_and_github_billing_api(tmp_path: Path) -> None:
    usage_file = tmp_path / "usage.json"

    # GitHub macOS 10x multiplier: 155 raw min -> 1550 billed min (77.5% of 2000 -> warn_75)
    raw, billed = record_build_usage("github", 155 * 60, repo="acme/app", month_key="2026-12", usage_path=usage_file)
    assert raw == 155
    assert billed == 1550

    # GitHub API returns 403 -> gracefully uses local usage.json estimate
    client_403 = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(403)))
    rep75 = preflight_quota_check(
        provider="github",
        repo="acme/app",
        token="tok",
        month_key="2026-12",
        usage_path=usage_file,
        http_client=client_403,
    )
    assert rep75.warning_level == "warn_75"
    assert rep75.source == "local_estimate"
    assert "$0 Actions spending budget cap" in rep75.message

    # GitHub API returns 1850/2000 -> 92.5% -> warn_90
    client_90 = httpx.Client(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                json={"total_minutes_used": 1850, "included_minutes": 2000},
            )
        )
    )
    rep90 = preflight_quota_check(
        provider="github",
        repo="acme/app",
        token="tok",
        month_key="2026-12",
        usage_path=usage_file,
        http_client=client_90,
    )
    assert rep90.warning_level == "warn_90"
    assert rep90.source == "github_api"

    # Codemagic uses 1x multiplier (500 min/mo) and self-hosted uses 0x
    _, cm_billed = record_build_usage("codemagic", 120, repo="acme/app", month_key="2026-12", usage_path=usage_file)
    assert cm_billed == 2
    rep_self = preflight_quota_check(provider="self-hosted", month_key="2026-12", usage_path=usage_file)
    assert rep_self.warning_level == "ok"
    assert rep_self.multiplier == 0


def test_codemagic_builder_and_init_budget_guidance(tmp_path: Path) -> None:
    proj = _make_flutter_project(tmp_path / "cm_app")
    runner = CliRunner()
    res = runner.invoke(
        app,
        [
            "init",
            "--project",
            str(proj),
            "--provider",
            "codemagic",
            "--codemagic-app-id",
            "cm123",
        ],
    )
    assert res.exit_code == 0, res.stdout
    assert "$0 Actions spending budget cap" in res.stdout
    assert (proj / "codemagic.yaml").is_file()
    cfg = json.loads((proj / "wintoios.json").read_text(encoding="utf-8"))
    assert cfg["provider"] == "codemagic"
    assert cfg["codemagic_app_id"] == "cm123"

    # Codemagic REST API mock
    def cm_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/builds":
            return httpx.Response(200, json={"buildId": "b-999"})
        if request.method == "GET" and request.url.path == "/builds/b-999":
            return httpx.Response(
                200,
                json={
                    "build": {
                        "status": "finished",
                        "artefacts": [
                            {
                                "name": "Runner-unsigned.ipa",
                                "url": "https://api.codemagic.io/artifacts/1/Runner-unsigned.ipa",
                            }
                        ],
                    }
                },
            )
        if request.method == "GET" and request.url.path.endswith("Runner-unsigned.ipa"):
            return httpx.Response(200, content=b"CM_IPA_BYTES")
        return httpx.Response(404)

    cm_client = httpx.Client(transport=httpx.MockTransport(cm_handler))
    builder = CodemagicBuilder("cm123", token="cm-tok", http_client=cm_client)
    bid = builder.trigger_build("_wintoios-cm-1")
    bdata = builder.wait_for_build(bid, poll_interval=0.01)
    ipa = builder.download_unsigned_ipa(bdata, proj / "dist", "budget_app")
    assert ipa.read_bytes() == b"CM_IPA_BYTES"


def test_per_user_codemagic_app_id_resolution(tmp_path: Path, monkeypatch) -> None:
    from wintoios.config import GlobalConfig
    from wintoios.github_builder.codemagic import resolve_codemagic_app_id

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.delenv("CODEMAGIC_APP_ID", raising=False)

    # 1. Falls back to project config value when env & GlobalConfig are empty
    assert resolve_codemagic_app_id("cfg-id", project_key="org/repo") == "cfg-id"

    # 2. Per-user GlobalConfig overrides wintoios.json
    gcfg = GlobalConfig()
    gcfg.codemagic_app_ids["org/repo"] = "user-global-id"
    gcfg.save()
    assert resolve_codemagic_app_id("cfg-id", project_key="org/repo") == "user-global-id"

    # 3. CODEMAGIC_APP_ID env var overrides everything
    monkeypatch.setenv("CODEMAGIC_APP_ID", "env-id")
    assert resolve_codemagic_app_id("cfg-id", project_key="org/repo") == "env-id"


def test_configure_ci_provider_saves_per_user_keys(tmp_path: Path, monkeypatch) -> None:
    from wintoios.cli.pipeline import configure_ci_provider
    from wintoios.config import ProjectConfig
    from wintoios.github_builder.codemagic import resolve_codemagic_app_id, resolve_codemagic_token

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))
    monkeypatch.delenv("CODEMAGIC_APP_ID", raising=False)
    monkeypatch.delenv("CODEMAGIC_API_TOKEN", raising=False)

    proj = _make_flutter_project(tmp_path / "proj")
    ProjectConfig(project_name="budget_app", bundle_id="com.acme.budget", github_repo="acme/app").save(proj)

    updated = configure_ci_provider(
        proj,
        provider="codemagic",
        codemagic_app_id="6b193a86",
        codemagic_api_token="cm-secret-tok",
    )
    assert updated.provider == "codemagic"
    assert (proj / "codemagic.yaml").is_file()
    assert resolve_codemagic_app_id(updated.codemagic_app_id, project_key="acme/app") == "6b193a86"
    assert resolve_codemagic_token() == "cm-secret-tok"


def test_codemagic_failure_reports_failed_step_logs_and_url() -> None:
    from wintoios.github_builder.actions import GitHubBuilderError

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/builds/b-fail":
            return httpx.Response(
                200,
                json={
                    "build": {
                        "status": "failed",
                        "message": "Step failed",
                        "buildActions": [
                            {"name": "Fetch Dart dependencies", "status": "finished"},
                            {
                                "name": "Install CocoaPods",
                                "status": "failed",
                                "message": "pod install exited 1",
                                "logUrl": "https://api.codemagic.io/logs/step2.log",
                            },
                        ],
                    }
                },
            )
        if request.url.path == "/logs/step2.log":
            return httpx.Response(200, text="Analyzing dependencies\n[!] CocoaPods could not find compatible versions\n")
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    builder = CodemagicBuilder("cm123", token="cm-tok", http_client=client)
    try:
        builder.wait_for_build("b-fail", poll_interval=0.01)
        assert False, "Expected GitHubBuilderError on failed Codemagic build"
    except GitHubBuilderError as exc:
        msg = str(exc)
        assert "Install CocoaPods" in msg
        assert "CocoaPods could not find compatible versions" in msg
        assert "https://codemagic.io/app/cm123/build/b-fail" in msg
