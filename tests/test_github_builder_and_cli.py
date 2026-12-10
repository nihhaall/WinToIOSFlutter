"""Unit tests for git snapshot isolation, GitHub Actions builder, workflow template, and CLI."""

from __future__ import annotations

import io
import json
import plistlib
import subprocess
import zipfile
from pathlib import Path

import httpx
from typer.testing import CliRunner

from wintoios import __version__
from wintoios.cli.app import app
from wintoios.github_builder.actions import GitHubActionsBuilder
from wintoios.github_builder.snapshot import (
    create_ephemeral_snapshot,
    delete_remote_snapshot,
    push_snapshot,
)
from wintoios.workflow_templates import load_workflow_template


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def test_ephemeral_snapshot_captures_uncommitted_changes_without_touching_main(tmp_path: Path) -> None:
    remote_bare = tmp_path / "remote.git"
    remote_bare.mkdir()
    _git(remote_bare, "init", "--bare")

    repo = tmp_path / "app"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "dev@example.com")
    _git(repo, "config", "user.name", "Dev")
    _git(repo, "remote", "add", "origin", str(remote_bare))

    (repo / "lib").mkdir()
    (repo / "lib" / "main.dart").write_text("void main() {}\n", encoding="utf-8")
    _git(repo, "add", "lib/main.dart")
    _git(repo, "commit", "-m", "Initial commit")
    _git(repo, "push", "-u", "origin", "main")
    original_main_sha = _git(repo, "rev-parse", "main")

    # Local uncommitted edit + brand-new untracked file + dist artifact (should be excluded)
    (repo / "lib" / "main.dart").write_text("void main() => print('hot');\n", encoding="utf-8")
    (repo / "lib" / "extra.dart").write_text("const int x = 1;\n", encoding="utf-8")
    (repo / "dist").mkdir()
    (repo / "dist" / "old-unsigned.ipa").write_bytes(b"stale")

    snapshot = create_ephemeral_snapshot(repo, "run-123")
    push_snapshot(repo, snapshot)

    # `main` branch and working status must remain untouched
    assert _git(repo, "rev-parse", "main") == original_main_sha
    assert _git(repo, "rev-parse", "origin/main") == original_main_sha

    status = _git(repo, "status", "--porcelain")
    assert "M lib/main.dart" in status
    assert "?? lib/extra.dart" in status

    # Remote temporary ref contains uncommitted & untracked files, excluding dist/
    tree_files = _git(remote_bare, "ls-tree", "-r", "--name-only", snapshot.ref_name).splitlines()
    assert "lib/main.dart" in tree_files
    assert "lib/extra.dart" in tree_files
    assert not any(f.startswith("dist/") for f in tree_files)

    # Clean up remote ref
    assert delete_remote_snapshot(repo, snapshot) is True
    remaining_refs = _git(remote_bare, "for-each-ref")
    assert snapshot.ref_name not in remaining_refs


def test_github_actions_builder_downloads_ipa_and_cleans_stale_dist(tmp_path: Path) -> None:
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    stale_signed = dist_dir / "App-signed-signed.ipa"
    stale_signed.write_bytes(b"stale")

    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w") as zf:
        zf.writestr("Runner-unsigned.ipa", b"FRESH_UNSIGNED_IPA")
    artifact_bytes = zip_buf.getvalue()

    poll_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_count
        path = request.url.path
        if request.method == "POST" and path.endswith("/dispatches"):
            return httpx.Response(204)
        if request.method == "GET" and path.endswith("/workflows/wintoios-build.yml/runs"):
            return httpx.Response(
                200,
                json={
                    "workflow_runs": [
                        {
                            "id": 777,
                            "name": "winToIOS Build [run-xyz]",
                            "html_url": "https://github.com/org/app/actions/runs/777",
                        }
                    ]
                },
            )
        if request.method == "GET" and path.endswith("/actions/runs/777"):
            poll_count += 1
            if poll_count == 1:
                return httpx.Response(200, json={"id": 777, "status": "in_progress"})
            return httpx.Response(
                200,
                json={
                    "id": 777,
                    "status": "completed",
                    "conclusion": "success",
                    "html_url": "https://github.com/org/app/actions/runs/777",
                },
            )
        if request.method == "GET" and path.endswith("/actions/runs/777/jobs"):
            return httpx.Response(
                200,
                json={"jobs": [{"steps": [{"name": "Build unsigned iOS Debug app", "status": "in_progress"}]}]},
            )
        if request.method == "GET" and path.endswith("/actions/runs/777/artifacts"):
            return httpx.Response(
                200,
                json={
                    "artifacts": [
                        {
                            "name": "wintoios-unsigned-ipa",
                            "archive_download_url": "https://api.github.com/repos/org/app/actions/artifacts/9/zip",
                        }
                    ]
                },
            )
        if request.method == "GET" and path.endswith("/artifacts/9/zip"):
            return httpx.Response(200, content=artifact_bytes)
        return httpx.Response(404)

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    builder = GitHubActionsBuilder("org/app", token="ghp_test", http_client=http_client)
    builder.trigger_workflow(snapshot_ref="refs/wintoios/snap-run-xyz", run_id="run-xyz")
    run_obj = builder.find_dispatched_run(
        run_id="run-xyz",
        dispatched_after=__import__("datetime").datetime.now(__import__("datetime").timezone.utc),
        poll_interval=0.01,
    )
    assert run_obj["id"] == 777

    statuses: list[str] = []
    builder.wait_for_run(
        777,
        on_status=lambda _st, msg: statuses.append(msg),
        poll_interval=0.01,
    )
    assert any("Build unsigned iOS Debug app" in s for s in statuses)

    out_ipa = builder.download_unsigned_ipa(777, dist_dir)
    assert out_ipa == dist_dir / "Runner-unsigned.ipa"
    assert out_ipa.read_bytes() == b"FRESH_UNSIGNED_IPA"
    assert not stale_signed.exists()


def test_workflow_template_matches_repo_and_has_required_steps() -> None:
    template_text = load_workflow_template()
    repo_workflow = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "wintoios-build.yml"
    assert repo_workflow.is_file()
    assert repo_workflow.read_text(encoding="utf-8") == template_text

    assert "macos-latest" in template_text
    assert "timeout-minutes: 20" in template_text
    assert "concurrency:" in template_text
    assert "cancel-in-progress: true" in template_text
    assert "flutter build ios --debug --no-codesign" in template_text
    assert "ARCHS: arm64" in template_text
    assert "build/ios" in template_text
    assert "Payload" in template_text
    assert "ios/Pods" in template_text
    assert "DerivedData" in template_text
    assert "if: always()" in template_text
    assert "--no-enable-swift-package-manager" in template_text

    from wintoios.workflow_templates import load_codemagic_template

    cm_text = load_codemagic_template()
    assert "--no-enable-swift-package-manager" in cm_text
    assert "pod install || pod install --repo-update" in cm_text


def test_cli_version_and_init(tmp_path: Path) -> None:
    proj = tmp_path / "my_flutter_app"
    (proj / "ios" / "Runner.xcodeproj").mkdir(parents=True)
    (proj / "ios" / "Runner").mkdir(parents=True)
    (proj / "pubspec.yaml").write_text("name: my_flutter_app\n", encoding="utf-8")
    (proj / "ios" / "Runner.xcodeproj" / "project.pbxproj").write_text(
        'PRODUCT_BUNDLE_IDENTIFIER = "com.acme.myflutterapp";\n',
        encoding="utf-8",
    )
    with (proj / "ios" / "Runner" / "Info.plist").open("wb") as fh:
        plistlib.dump({"CFBundleName": "my_flutter_app"}, fh)

    runner = CliRunner()
    ver_res = runner.invoke(app, ["--version"])
    assert ver_res.exit_code == 0
    assert __version__ in ver_res.stdout

    init_res = runner.invoke(
        app,
        [
            "init",
            "--project",
            str(proj),
            "--repo",
            "acme/my_flutter_app",
            "--patch-plist",
        ],
    )
    assert init_res.exit_code == 0, init_res.stdout
    assert (proj / "wintoios.json").is_file()
    assert (proj / ".github" / "workflows" / "wintoios-build.yml").is_file()

    cfg = json.loads((proj / "wintoios.json").read_text(encoding="utf-8"))
    assert cfg["project_name"] == "my_flutter_app"
    assert cfg["bundle_id"] == "com.acme.myflutterapp"
    assert cfg["github_repo"] == "acme/my_flutter_app"

    with (proj / "ios" / "Runner" / "Info.plist").open("rb") as fh:
        plist_after = plistlib.load(fh)
    assert "_dartobservatory._tcp" in plist_after["NSBonjourServices"]


def test_cli_doctor_and_run_flag_validation(tmp_path: Path, monkeypatch) -> None:
    from wintoios.device_bridge.doctor import DoctorReport
    from wintoios.device_bridge.models import DoctorCheck

    runner = CliRunner()

    # Conflicting run flags should fail cleanly with exit code 2
    bad_run = runner.invoke(app, ["run", "--rebuild", "--fast"])
    assert bad_run.exit_code == 2

    # Doctor failing check exits 1 and displays actionable Fix hint
    monkeypatch.setattr(
        "wintoios.cli.app.run_doctor",
        lambda auto_mount_ddi=True: DoctorReport(
            checks=[
                DoctorCheck("Flutter SDK", True, "Flutter 3.x"),
                DoctorCheck("usbmuxd", False, "Not running", fix_hint="Install iTunes drivers."),
            ]
        ),
    )
    doc_fail = runner.invoke(app, ["doctor", "--no-mount"])
    assert doc_fail.exit_code == 1
    assert "How to Fix & Pass" in doc_fail.stdout
    assert "Install iTunes drivers." in doc_fail.stdout

    # Doctor all passing exits 0
    monkeypatch.setattr(
        "wintoios.cli.app.run_doctor",
        lambda auto_mount_ddi=True: DoctorReport(
            checks=[DoctorCheck("Flutter SDK", True, "Flutter 3.x")]
        ),
    )
    doc_ok = runner.invoke(app, ["doctor", "--no-mount"])
    assert doc_ok.exit_code == 0
    assert "All checks passed!" in doc_ok.stdout


def test_pipeline_fast_and_install_modes(tmp_path: Path, monkeypatch) -> None:
    from datetime import datetime, timedelta, timezone
    from wintoios.cli.pipeline import execute_run_pipeline
    from wintoios.config import ProjectConfig
    from wintoios.device_bridge.models import IOSDevice

    proj = tmp_path / "demo_app"
    (proj / "ios" / "Runner.xcodeproj").mkdir(parents=True)
    (proj / "dist").mkdir(parents=True)
    (proj / "pubspec.yaml").write_text("name: demo_app\n", encoding="utf-8")

    p12 = tmp_path / "paid.p12"
    p12.write_bytes(b"p12")
    prof = tmp_path / "paid.mobileprovision"
    now = datetime.now(timezone.utc)
    prof.write_bytes(
        b"CMS"
        + plistlib.dumps(
            {
                "UUID": "u1",
                "Name": "Paid",
                "TeamIdentifier": ["T1"],
                "TeamName": "Acme",
                "ProvisionedDevices": ["UDID-99"],
                "ExpirationDate": now + timedelta(days=30),
                "Entitlements": {"application-identifier": "T1.com.acme.demo"},
            }
        )
        + b"END"
    )
    unsigned_ipa = proj / "dist" / "demo_app-unsigned.ipa"
    with zipfile.ZipFile(unsigned_ipa, "w") as zf:
        zf.writestr(
            "Payload/Runner.app/Info.plist",
            plistlib.dumps({"CFBundleIdentifier": "com.acme.demo", "CFBundleExecutable": "Runner"}),
        )

    ProjectConfig(
        project_name="demo_app",
        bundle_id="com.acme.demo",
        signing_mode="p12",
        p12_path=str(p12),
        mobileprovision_path=str(prof),
    ).save(proj)

    events: list[str] = []

    class _StubBridge:
        def select_device(self, udid=None):
            return IOSDevice("UDID-99", "Test iPhone", "iPhone16,1", "17.5")

        def ensure_ddi_mounted(self, udid: str):
            events.append(f"ddi:{udid}")

        def install_ipa(self, udid: str, ipa_path: Path):
            events.append(f"install:{ipa_path.name}")

    monkeypatch.setattr("wintoios.cli.pipeline.DeviceBridge", _StubBridge)
    monkeypatch.setattr(
        "wintoios.cli.pipeline.attach_and_debug",
        lambda **kw: (events.append(f"attach:{kw['bundle_id']}:first={kw['is_first_launch_after_install']}"), 0)[1],
    )

    # Fast mode skips build and install
    rc_fast = execute_run_pipeline(mode="fast", project_root=proj)
    assert rc_fast == 0
    assert events == ["ddi:UDID-99", "attach:com.acme.demo:first=False"]

    # Install mode signs existing unsigned IPA and installs without GitHub build
    events.clear()
    fake_zsign = tmp_path / "zsign.exe"
    fake_zsign.write_bytes(b"exe")
    monkeypatch.setenv("WINTOIOS_ZSIGN_PATH", str(fake_zsign))
    monkeypatch.setenv("WINTOIOS_P12_PASSWORD", "")

    def fake_subproc(cmd, capture_output=False, text=False, check=False):
        out_path = Path(cmd[cmd.index("-o") + 1])
        out_path.write_bytes(b"SIGNED")
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_subproc)
    rc_install = execute_run_pipeline(mode="install", project_root=proj)
    assert rc_install == 0
    assert events == ["ddi:UDID-99", "install:demo_app-signed.ipa", "attach:com.acme.demo:first=True"]


def test_trigger_with_bootstrap_uploads_workflow_on_404_and_retries(monkeypatch) -> None:
    from wintoios.github_builder.actions import GitHubActionsBuilder, WorkflowNotFoundError

    monkeypatch.setattr("wintoios.github_builder.actions.time.sleep", lambda _s: None)

    uploaded = False
    dispatch_attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal uploaded, dispatch_attempts
        path = request.url.path
        if request.method == "POST" and path.endswith("/dispatches"):
            dispatch_attempts += 1
            if not uploaded:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(204)
        if request.method == "GET" and path == "/repos/org/app":
            return httpx.Response(200, json={"default_branch": "main"})
        if request.method == "GET" and path.endswith("/contents/.github/workflows/wintoios-build.yml"):
            return httpx.Response(404)
        if request.method == "PUT" and path.endswith("/contents/.github/workflows/wintoios-build.yml"):
            uploaded = True
            return httpx.Response(201, json={"content": {"name": "wintoios-build.yml"}})
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    builder = GitHubActionsBuilder("org/app", token="ghp_test", http_client=client)

    # Declining upload raises WorkflowNotFoundError with manual git fix
    try:
        builder._trigger_with_bootstrap(
            snapshot_ref="refs/wintoios/snap-1",
            run_id="run-1",
            flutter_channel="stable",
            app_name="Runner",
            runner_label="macos-latest",
            workflow_content="name: test\n",
            confirm_workflow_upload=lambda _msg: False,
            on_status=None,
        )
        assert False, "Expected WorkflowNotFoundError when user declines"
    except WorkflowNotFoundError as exc:
        assert "git add .github/workflows/wintoios-build.yml" in str(exc)

    # Accepting upload creates the workflow file on GitHub and retries dispatch
    dispatch_attempts = 0
    builder._trigger_with_bootstrap(
        snapshot_ref="refs/wintoios/snap-1",
        run_id="run-1",
        flutter_channel="stable",
        app_name="Runner",
        runner_label="macos-latest",
        workflow_content="name: test\n",
        confirm_workflow_upload=lambda _msg: True,
        on_status=None,
    )
    assert uploaded is True
    assert dispatch_attempts == 2


def test_trigger_with_bootstrap_switches_to_remote_default_branch() -> None:
    from wintoios.github_builder.actions import GitHubActionsBuilder

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path.endswith("/dispatches"):
            body = json.loads(request.content.decode("utf-8"))
            if body.get("ref") == "master":
                return httpx.Response(204)
            return httpx.Response(404)
        if request.method == "GET" and path == "/repos/org/app":
            return httpx.Response(200, json={"default_branch": "master"})
        if request.method == "GET" and path.endswith("/contents/.github/workflows/wintoios-build.yml"):
            if request.url.params.get("ref") == "master":
                return httpx.Response(200, json={"sha": "abc123"})
            return httpx.Response(404)
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    builder = GitHubActionsBuilder("org/app", token="ghp_test", default_branch="main", http_client=client)
    builder._trigger_with_bootstrap(
        snapshot_ref="refs/wintoios/snap-2",
        run_id="run-2",
        flutter_channel="stable",
        app_name="Runner",
        runner_label="macos-latest",
        workflow_content=None,
        confirm_workflow_upload=None,
        on_status=None,
    )
    assert builder.default_branch == "master"


def test_ensure_project_ready_for_build_auto_patches_plist_and_updates_template(tmp_path: Path) -> None:
    from wintoios.cli.pipeline import ensure_project_ready_for_build
    from wintoios.config import ProjectConfig

    proj = tmp_path / "auto_proj"
    (proj / "ios" / "Runner.xcodeproj").mkdir(parents=True)
    (proj / "ios" / "Runner").mkdir(parents=True)
    (proj / "pubspec.yaml").write_text("name: auto_proj\n", encoding="utf-8")
    with (proj / "ios" / "Runner" / "Info.plist").open("wb") as fh:
        plistlib.dump({"CFBundleName": "auto_proj"}, fh)

    # Simulate an older winToIOSFlutter codemagic.yaml without SwiftPM fallback
    (proj / "codemagic.yaml").write_text("workflows:\n  wintoios-ios-debug:\n    name: winToIOSFlutter old\n", encoding="utf-8")

    cfg = ProjectConfig(project_name="auto_proj", bundle_id="com.acme.auto", provider="codemagic")
    notices: list[str] = []
    ensure_project_ready_for_build(proj, cfg, on_status=notices.append)

    with (proj / "ios" / "Runner" / "Info.plist").open("rb") as fh:
        plist_after = plistlib.load(fh)
    assert "_dartobservatory._tcp" in plist_after["NSBonjourServices"]
    assert "NSLocalNetworkUsageDescription" in plist_after
    assert "--no-enable-swift-package-manager" in (proj / "codemagic.yaml").read_text(encoding="utf-8")
    assert any("Info.plist" in m for m in notices)
    assert any("codemagic.yaml" in m for m in notices)

    # Custom non-winToIOSFlutter codemagic.yaml should NOT be overwritten
    (proj / "codemagic.yaml").write_text("workflows:\n  custom:\n    name: Custom CI\n", encoding="utf-8")
    ensure_project_ready_for_build(proj, cfg)
    assert "Custom CI" in (proj / "codemagic.yaml").read_text(encoding="utf-8")


def test_run_auto_initializes_fresh_flutter_project(tmp_path: Path, monkeypatch) -> None:
    from wintoios.cli.app import _ensure_initialized_for_run

    proj = tmp_path / "fresh_app"
    (proj / "ios" / "Runner.xcodeproj").mkdir(parents=True)
    (proj / "ios" / "Runner").mkdir(parents=True)
    (proj / "pubspec.yaml").write_text("name: fresh_app\n", encoding="utf-8")
    (proj / "ios" / "Runner.xcodeproj" / "project.pbxproj").write_text(
        'PRODUCT_BUNDLE_IDENTIFIER = "com.acme.fresh";\n',
        encoding="utf-8",
    )
    with (proj / "ios" / "Runner" / "Info.plist").open("wb") as fh:
        plistlib.dump({"CFBundleName": "fresh_app"}, fh)

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))
    monkeypatch.delenv("CODEMAGIC_APP_ID", raising=False)
    resolved = _ensure_initialized_for_run(proj, yes=True)
    assert resolved == proj
    assert (proj / "wintoios.json").is_file()
    with (proj / "ios" / "Runner" / "Info.plist").open("rb") as fh:
        plist_after = plistlib.load(fh)
    assert "_dartobservatory._tcp" in plist_after["NSBonjourServices"]



