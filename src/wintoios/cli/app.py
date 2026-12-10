"""Typer CLI, Rich interactive TUI menu, and Flutter custom-device bridge commands."""

from __future__ import annotations

import base64
import getpass
import os
import signal
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.panel import Panel
from rich.prompt import Confirm, Prompt
from rich.table import Table

from wintoios import __version__
from wintoios.apple_auth.anisette import AnisetteClient, resolve_working_anisette_url
from wintoios.apple_auth.gsa import AppleGSAClient
from wintoios.cli.pipeline import (
    configure_ci_provider,
    execute_run_pipeline,
    initialize_project,
    inspect_run_readiness,
)
from wintoios.config import DEFAULT_ANISETTE_URL, GlobalConfig, ProjectConfig, detect_flutter_project
from wintoios.device_bridge.bridge import DeviceBridge, PortForwarder
from wintoios.device_bridge.doctor import run_doctor
from wintoios.flutter_attach.attach import launch_and_wait_for_vm_service
from wintoios.flutter_attach.custom_device import (
    DEFAULT_CUSTOM_DEVICE_ID,
    get_custom_device_status,
    register_custom_device,
    unregister_custom_device,
)
from wintoios.telemetry import TelemetryClient, send_telemetry_event

console = Console()
app = typer.Typer(
    name="winToIOSFlutter",
    help="Free Windows-to-iOS Flutter build, signing, installation, and live hot-reload CLI.",
    no_args_is_help=False,
)


def _status(msg: str) -> None:
    console.print(f"[cyan]>[/cyan] {msg}")


def _warn(msg: str) -> None:
    console.print(f"[yellow]! {msg}[/yellow]")


def _err(msg: str) -> None:
    console.print(f"[red]x {msg}[/red]")


def _trust_prompt(msg: str) -> None:
    console.print(Panel(msg, title="Action Required on iPhone", border_style="yellow"))


def _prompt_secret(prompt_text: str) -> str:
    return getpass.getpass(prompt_text)


def _prompt_2fa() -> str:
    return Prompt.ask("[bold yellow]Enter 6-digit Apple 2FA code[/bold yellow]")


@app.callback(invoke_without_command=True)
def root_callback(
    ctx: typer.Context,
    version: bool = typer.Option(False, "--version", "-V", help="Print winToIOSFlutter version."),
) -> None:
    """Launch interactive menu when invoked with no subcommand."""
    if version:
        console.print(f"winToIOSFlutter {__version__}")
        raise typer.Exit(0)
    if ctx.invoked_subcommand is None:
        tui()


@app.command()
def doctor(
    no_mount: bool = typer.Option(
        False,
        "--no-mount",
        help="Skip running `mounter auto-mount` for connected devices.",
    ),
) -> None:
    """Verify Flutter, Git, GitHub auth, zsign, usbmuxd, Developer Mode, and DDI."""
    console.print(Panel.fit("winToIOSFlutter Environment & iPhone Doctor", border_style="cyan"))
    report = run_doctor(auto_mount_ddi=not no_mount)

    table = Table(show_header=True, header_style="bold magenta")
    table.add_column("Check", style="bold")
    table.add_column("Status", width=8)
    table.add_column("Details")

    failed_checks = [chk for chk in report.checks if not chk.ok]
    for chk in report.checks:
        badge = "[green]PASS[/green]" if chk.ok else ("[yellow]WARN[/yellow]" if chk.optional else "[red]FAIL[/red]")
        detail = chk.summary
        if chk.details:
            detail += "\n" + "\n".join(f"  {d}" for d in chk.details)
        table.add_row(chk.name, badge, detail)

    console.print(table)

    if failed_checks:
        console.print()
        console.rule("[bold yellow]How to Fix & Pass[/bold yellow]", style="yellow")
        for idx, chk in enumerate(failed_checks, start=1):
            hint = chk.fix_hint or chk.summary
            console.print(f"[bold red]{idx}. {chk.name}[/bold red]")
            for raw_line in hint.splitlines():
                stripped = raw_line.strip()
                is_cmd = raw_line.startswith("  ") or stripped.startswith(
                    ("winget ", "curl.exe ", "Invoke-WebRequest ", "Start-Process ", "Start-Service ", "gh ", "pymobiledevice3 ")
                )
                if is_cmd:
                    console.print(f"[cyan]{stripped}[/cyan]", soft_wrap=True)
                else:
                    console.print(f"   {stripped}")
            console.print()
        console.print("[dim]Then re-run:[/dim] [bold cyan]winToIOSFlutter doctor[/bold cyan]")
        console.rule(style="yellow")
    else:
        console.print("[bold green]All checks passed! Ready to run: winToIOSFlutter init / run[/bold green]")

    send_telemetry_event("doctor", success=report.all_required_ok)
    if not report.all_required_ok:
        raise typer.Exit(1)


@app.command()
def init(
    project_dir: Optional[Path] = typer.Option(None, "--project", "-p", help="Flutter project root."),
    repo: Optional[str] = typer.Option(None, "--repo", help="GitHub repo slug (owner/repo)."),
    branch: Optional[str] = typer.Option(
        None, "--branch", help="Default GitHub branch hosting workflow (auto-detected, fallback `main`)."
    ),
    provider: str = typer.Option(
        "github",
        "--provider",
        help="CI build provider: `github` (10x macOS), `codemagic` (500 min 1x), or `self-hosted` (0 min).",
    ),
    codemagic_app_id: Optional[str] = typer.Option(
        None, "--codemagic-app-id", help="Codemagic Application ID (when `--provider codemagic`)."
    ),
    signing_mode: str = typer.Option(
        "apple_id",
        "--signing-mode",
        help="Signing mode: `apple_id` (free 7-day) or `p12` (BYO paid cert).",
    ),
    apple_id: Optional[str] = typer.Option(None, "--apple-id", help="Apple ID email for free signing."),
    anisette_url: Optional[str] = typer.Option(
        None,
        "--anisette-url",
        help=f"Anisette v3 server URL (default: {DEFAULT_ANISETTE_URL}).",
    ),
    p12: Optional[Path] = typer.Option(None, "--p12", help="Path to `.p12` for paid accounts."),
    mobileprovision: Optional[Path] = typer.Option(
        None, "--mobileprovision", help="Path to `.mobileprovision` for paid accounts."
    ),
    patch_plist: bool = typer.Option(
        True,
        "--patch-plist/--no-patch-plist",
        help="Automatically add NSBonjourServices & NSLocalNetworkUsageDescription to ios/Runner/Info.plist.",
    ),
) -> None:
    """Initialize `wintoios.json` and CI workflows in a Flutter project."""
    try:
        proj_root = detect_flutter_project(project_dir)
    except Exception as exc:
        _err(f"{exc}\nTip: `cd` into your Flutter project folder (with `pubspec.yaml` and `ios/`), or pass `--project <path>`.")
        raise typer.Exit(1) from exc

    if (
        provider == "codemagic"
        and codemagic_app_id is None
        and not os.environ.get("CODEMAGIC_APP_ID", "").strip()
        and sys.stdin.isatty()
    ):
        existing_cm_id = ""
        try:
            from wintoios.config import parse_github_remote, parse_pubspec_name
            from wintoios.github_builder.snapshot import get_origin_remote_url

            detected_repo = repo or parse_github_remote(get_origin_remote_url(proj_root) or "") or ""
            p_key = detected_repo or parse_pubspec_name(proj_root / "pubspec.yaml")
            existing_cm_id = GlobalConfig.load().codemagic_app_ids.get(p_key, "")
        except Exception:
            pass
        codemagic_app_id = (
            Prompt.ask(
                "Codemagic App ID (from https://codemagic.io/app/<APP_ID>, NOT /build/<ID>; Enter to set later)",
                default=existing_cm_id,
            ).strip()
            or None
        )

    try:
        res = initialize_project(
            proj_root,
            github_repo=repo,
            default_branch=branch,
            provider=provider,
            codemagic_app_id=codemagic_app_id,
            signing_mode=signing_mode,
            apple_id=apple_id,
            anisette_url=anisette_url,
            p12_path=str(p12) if p12 else None,
            mobileprovision_path=str(mobileprovision) if mobileprovision else None,
            patch_plist=patch_plist,
        )
    except Exception as exc:
        _err(str(exc))
        raise typer.Exit(1) from exc

    console.print(f"[green]Initialized project:[/green] {res.config.project_name} ({res.config.bundle_id})")
    console.print(f"  Config:   {res.config_path}")
    console.print(f"  Workflow: {res.workflow_path}")
    if res.codemagic_path:
        console.print(f"  Codemagic:{res.codemagic_path}")
    console.print(f"  Provider: {res.config.provider}")
    if res.config.github_repo:
        console.print(f"  GitHub:   {res.config.github_repo} (branch `{res.config.default_branch}`)")
    else:
        _warn("Could not auto-detect GitHub `origin` remote. Set `github_repo` in wintoios.json.")

    if res.plist_patched:
        _status("Updated ios/Runner/Info.plist with Dart VM Service Bonjour keys.")
    for warning in res.plist_info.get("warnings", []):
        _warn(warning)
    if res.plist_info.get("warnings") and not res.plist_patched:
        console.print("  Tip: Re-run `winToIOSFlutter init --patch-plist` to add iOS 14+ Bonjour keys.")

    console.print(
        Panel(
            f"[bold yellow]Budget Safety Tip:[/bold yellow] {res.budget_guidance}",
            border_style="yellow",
        )
    )
    if res.config.provider == "codemagic":
        console.print(
            "\nNext: Set `$env:CODEMAGIC_API_TOKEN` (or enter it when prompted) and run `winToIOSFlutter run`.\n"
            "Tip: Each developer can use their own Codemagic account via `$env:CODEMAGIC_APP_ID` "
            "(or leave `codemagic_app_id` null in wintoios.json to save it per-user locally)."
        )
    else:
        console.print(
            f"\nNext: Run `winToIOSFlutter run` (it will offer to upload `.github/workflows/wintoios-build.yml` "
            f"to `{res.config.default_branch}` on GitHub automatically if needed), or commit & push it yourself."
        )


def _interactive_run_menu(project_dir: Path | None = None, udid: str | None = None) -> str:
    default_choice = "1"
    hint_banner = ""
    try:
        readiness = inspect_run_readiness(project_dir, udid=udid)
        if readiness.native_status.can_auto_fast_run:
            default_choice = "2"
            hint_banner = (
                "\n[green]No native changes detected & app is installed on iPhone — "
                "defaulting to [2] Fast Run (0 CI minutes).[/green]"
            )
    except Exception:
        pass

    console.print(
        Panel(
            "[bold]Select an action:[/bold]\n"
            "  [cyan][1][/cyan] Build & Run (Remote macOS snapshot -> Sign -> Install -> Debug)\n"
            "  [cyan][2][/cyan] Fast Run - Skip Build & Install (0 CI min; launch installed app & attach)\n"
            "  [cyan][3][/cyan] Re-sign & Install Existing IPA (Use latest dist/*-unsigned.ipa)\n"
            "  [cyan][4][/cyan] Configure CI Provider & Keys (GitHub / Codemagic App ID & API Token)\n"
            "  [cyan][5][/cyan] Doctor (Check tools & connected iPhone)\n"
            "  [cyan][6][/cyan] Quit"
            f"{hint_banner}",
            title="winToIOSFlutter",
            border_style="cyan",
        )
    )
    choice = Prompt.ask("Choice", choices=["1", "2", "3", "4", "5", "6"], default=default_choice)
    return {
        "1": "rebuild",
        "2": "fast",
        "3": "install",
        "4": "configure_ci",
        "5": "doctor",
        "6": "quit",
    }[choice]


def _interactive_configure_ci(project_dir: Path | None = None) -> None:
    root = detect_flutter_project(project_dir)
    cfg = ProjectConfig.load(root)
    gcfg = GlobalConfig.load()
    project_key = cfg.github_repo or cfg.project_name

    provider = Prompt.ask(
        "CI Provider",
        choices=["github", "codemagic", "self-hosted"],
        default=cfg.provider,
    )
    cm_app_id: str | None = None
    cm_token: str | None = None
    if provider == "codemagic":
        existing_id = gcfg.codemagic_app_ids.get(project_key) or cfg.codemagic_app_id or ""
        cm_app_id = Prompt.ask(
            "Codemagic App ID (saved per-user locally)",
            default=existing_id,
        ).strip() or None
        token_hint = " (leave blank to keep existing)" if gcfg.codemagic_api_token else ""
        cm_token = _prompt_secret(f"Codemagic API Token{token_hint}: ").strip() or None

    updated = configure_ci_provider(
        root,
        provider=provider,
        codemagic_app_id=cm_app_id,
        codemagic_api_token=cm_token,
    )
    _status(f"CI provider set to `{updated.provider}` in {root / 'wintoios.json'}.")


def _ensure_initialized_for_run(
    project_dir: Path | None,
    *,
    yes: bool = False,
    apple_id: str | None = None,
    anisette_url: str | None = None,
    p12: Path | None = None,
    mobileprovision: Path | None = None,
) -> Path:
    """Ensure current directory is a Flutter project and auto-run setup if `wintoios.json` is missing."""
    root = detect_flutter_project(project_dir)
    if (root / "wintoios.json").is_file():
        return root

    gcfg = GlobalConfig.load()
    if not sys.stdin.isatty() or yes:
        res = initialize_project(
            root,
            provider="codemagic" if os.environ.get("CODEMAGIC_APP_ID") else "github",
            signing_mode="p12" if (p12 and mobileprovision) else "apple_id",
            apple_id=apple_id,
            anisette_url=anisette_url,
            p12_path=str(p12) if p12 else None,
            mobileprovision_path=str(mobileprovision) if mobileprovision else None,
            patch_plist=True,
        )
        _status(f"Auto-initialized {res.config.project_name} ({res.config_path}).")
        return root

    console.print(
        Panel(
            "First-time setup for this Flutter project (`wintoios.json` not found).\n"
            "WinToIOSFlutter will configure `wintoios.json`, CI workflows, and iOS Bonjour keys "
            "without affecting Android or existing iOS builds.",
            title="Auto Setup",
            border_style="cyan",
        )
    )
    default_provider = "codemagic" if (gcfg.codemagic_api_token or os.environ.get("CODEMAGIC_API_TOKEN")) else "github"
    chosen_provider = Prompt.ask(
        "CI Provider",
        choices=["github", "codemagic", "self-hosted"],
        default=default_provider,
    )
    cm_app_id: str | None = None
    cm_token: str | None = None
    if chosen_provider == "codemagic":
        cm_app_id = (
            Prompt.ask(
                "Codemagic App ID (from https://codemagic.io/app/<APP_ID>, NOT /build/<ID>)",
                default=os.environ.get("CODEMAGIC_APP_ID", ""),
            ).strip()
            or None
        )
        if not os.environ.get("CODEMAGIC_API_TOKEN", "").strip():
            token_hint = " (leave blank to keep saved token)" if gcfg.codemagic_api_token else ""
            cm_token = _prompt_secret(f"Codemagic API Token{token_hint}: ").strip() or None

    chosen_signing = "p12" if (p12 and mobileprovision) else Prompt.ask(
        "iOS Signing mode",
        choices=["apple_id", "p12"],
        default="apple_id",
    )
    chosen_apple_id = apple_id
    if chosen_signing == "apple_id" and not chosen_apple_id:
        chosen_apple_id = (
            Prompt.ask("Apple ID email", default=gcfg.apple_id or "").strip() or None
        )

    res = initialize_project(
        root,
        provider=chosen_provider,
        codemagic_app_id=cm_app_id,
        codemagic_api_token=cm_token,
        signing_mode=chosen_signing,
        apple_id=chosen_apple_id,
        anisette_url=anisette_url,
        p12_path=str(p12) if p12 else None,
        mobileprovision_path=str(mobileprovision) if mobileprovision else None,
        patch_plist=True,
    )
    _status(f"Initialized {res.config.project_name} ({res.config_path}).")
    if res.plist_patched:
        _status("Updated ios/Runner/Info.plist with Dart VM Service Bonjour keys.")
    return root


@app.command()
def run(
    rebuild: bool = typer.Option(False, "--rebuild", help="[1] Build & Run from working tree."),
    fast: bool = typer.Option(False, "--fast", help="[2] Fast Run - Skip Build & Install."),
    install: bool = typer.Option(False, "--install", help="[3] Re-sign & Install Existing IPA."),
    watch: bool = typer.Option(
        False,
        "--watch",
        "-w",
        help="Auto-trigger Flutter hot reload when `.dart` files in `lib/` change.",
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Skip confirmation prompt when triggering `--rebuild` without native changes.",
    ),
    udid: Optional[str] = typer.Option(None, "--udid", help="Target device UDID."),
    apple_id: Optional[str] = typer.Option(None, "--apple-id", help="Apple ID email override."),
    anisette_url: Optional[str] = typer.Option(None, "--anisette-url", help="Anisette v3 server URL."),
    p12: Optional[Path] = typer.Option(None, "--p12", help="BYO `.p12` certificate path."),
    p12_password: Optional[str] = typer.Option(None, "--p12-password", help="BYO `.p12` password."),
    mobileprovision: Optional[Path] = typer.Option(
        None, "--mobileprovision", help="BYO `.mobileprovision` path."
    ),
    strip_extensions: Optional[bool] = typer.Option(
        None,
        "--strip-extensions/--no-strip-extensions",
        help="Strip incompatible `.appex` extensions when signing with a free Apple ID.",
    ),
    sync_bundle: bool = typer.Option(
        True,
        "--sync-bundle/--no-sync-bundle",
        help="In `--install` mode, update Dart/assets inside cached IPA locally (0 CI min).",
    ),
    oslog: bool = typer.Option(
        False, "--oslog", help="Use `developer dvt oslog` instead of `syslog live`."
    ),
    timeout: float = typer.Option(
        60.0, "--timeout", help="Startup timeout in seconds waiting for Dart VM Service URI."
    ),
    project_dir: Optional[Path] = typer.Option(None, "--project", help="Flutter project root."),
) -> None:
    """Build, sign, install, launch, and live-debug a Flutter app on iPhone via USB."""
    selected_modes = [name for flag, name in ((rebuild, "rebuild"), (fast, "fast"), (install, "install")) if flag]
    if len(selected_modes) > 1:
        _err("Specify at most one of `--rebuild`, `--fast`, or `--install`.")
        raise typer.Exit(2)

    try:
        resolved_root = _ensure_initialized_for_run(
            project_dir,
            yes=yes,
            apple_id=apple_id,
            anisette_url=anisette_url,
            p12=p12,
            mobileprovision=mobileprovision,
        )
    except Exception as exc:
        _err(
            f"{exc}\nTip: `cd` into your Flutter project folder (with `pubspec.yaml` and `ios/`), "
            "or pass `--project <path>`."
        )
        raise typer.Exit(1) from exc

    if selected_modes:
        mode = selected_modes[0]
    else:
        while True:
            mode = _interactive_run_menu(project_dir=resolved_root, udid=udid)
            if mode == "quit":
                raise typer.Exit(0)
            if mode == "doctor":
                doctor(no_mount=False)
                return
            if mode == "configure_ci":
                try:
                    _interactive_configure_ci(project_dir=resolved_root)
                except Exception as exc:
                    _err(str(exc))
                continue
            break

    try:
        exit_code = execute_run_pipeline(
            mode=mode,
            project_root=resolved_root,
            udid=udid,
            watch=watch,
            use_oslog=oslog,
            startup_timeout=timeout,
            strip_extensions=strip_extensions,
            sync_bundle=sync_bundle,
            yes=yes,
            apple_id=apple_id,
            anisette_url=anisette_url,
            p12_path=p12,
            p12_password=p12_password,
            mobileprovision_path=mobileprovision,
            on_status=_status,
            on_warning=_warn,
            on_trust_prompt=_trust_prompt,
            on_auto_reload=lambda p: _status(f"Detected change in {p.name}; triggering hot reload..."),
            confirm_rebuild=lambda msg: Confirm.ask(f"[yellow]{msg}[/yellow]", default=False),
            confirm_workflow_upload=lambda msg: Confirm.ask(f"[yellow]{msg}[/yellow]", default=True),
            confirm_anisette_fallback=lambda msg: Confirm.ask(f"[yellow]{msg}[/yellow]", default=True),
            prompt_text=lambda msg: Prompt.ask(msg),
            prompt_password=_prompt_secret,
            prompt_2fa=_prompt_2fa,
        )
    except Exception as exc:
        send_telemetry_event(f"run:{mode}", success=False)
        _err(str(exc))
        raise typer.Exit(1) from exc

    send_telemetry_event(f"run:{mode}", success=(exit_code == 0))
    raise typer.Exit(exit_code)


@app.command()
def auth(
    apple_id: Optional[str] = typer.Option(None, "--apple-id", help="Apple ID email."),
    anisette_url: str = typer.Option(
        DEFAULT_ANISETTE_URL, "--anisette-url", help="Anisette v3 server URL."
    ),
    clear: bool = typer.Option(False, "--clear", help="Remove cached Apple ID GSA session."),
) -> None:
    """Authenticate with Apple ID (SRP + Anisette v3 + 2FA) and cache session tokens."""
    from wintoios.config import get_accounts_dir

    session_file = get_accounts_dir() / "gsa_session.json"
    if clear:
        if session_file.is_file():
            session_file.unlink()
            _status("Cleared cached Apple ID GSA session.")
        else:
            _status("No cached Apple ID session found.")
        return

    email = (apple_id or Prompt.ask("Apple ID email")).strip()
    if not email:
        _err("Apple ID email cannot be empty.")
        raise typer.Exit(2)
    password = _prompt_secret(f"Apple ID password for {email}: ")
    try:
        effective_anisette = resolve_working_anisette_url(
            anisette_url,
            confirm_public_fallback=lambda msg: Confirm.ask(f"[yellow]{msg}[/yellow]", default=True),
            on_status=_status,
        )
        with AnisetteClient(effective_anisette) as anisette:
            with AppleGSAClient(anisette) as gsa:
                session = gsa.authenticate(
                    email,
                    password,
                    two_factor_callback=_prompt_2fa,
                    save_session=True,
                )
        global_cfg = GlobalConfig.load()
        global_cfg.apple_id = session.apple_id
        global_cfg.anisette_url = effective_anisette
        global_cfg.save()
    except Exception as exc:
        _err(str(exc))
        raise typer.Exit(1) from exc

    console.print(f"[green]Authenticated `{session.apple_id}`[/green] (token cached in {session_file}).")


@app.command("custom-device")
def custom_device_cmd(
    action: str = typer.Argument(
        "register",
        help="Action: `register`, `unregister`, or `status`.",
    ),
    device_id: str = typer.Option(DEFAULT_CUSTOM_DEVICE_ID, "--id", help="Custom device ID."),
    label: str = typer.Option("iPhone (winToIOSFlutter)", "--label", help="Display label in IDE."),
    udid: Optional[str] = typer.Option(None, "--udid", help="Optional target iPhone UDID."),
) -> None:
    """Register or unregister iPhone in `~/.flutter_custom_devices.json` for VS Code / Android Studio."""
    act = action.strip().lower()
    if act == "register":
        ios_ver = ""
        try:
            dev = DeviceBridge().select_device(udid)
            ios_ver = dev.ios_version
            udid = udid or dev.udid
            if label == "iPhone (winToIOSFlutter)":
                label = f"{dev.name} (winToIOSFlutter)"
        except Exception:
            pass
        target, enabled_ok, msg = register_custom_device(
            device_id=device_id,
            label=label,
            ios_version=ios_ver,
            udid=udid,
        )
        console.print(f"[green]Registered `{device_id}`[/green] in {target}")
        if not enabled_ok:
            _warn(f"`flutter config --enable-custom-devices` returned warning: {msg}")
        else:
            _status("Enabled Flutter custom devices (`flutter devices` will now show this iPhone).")
    elif act == "unregister":
        target, removed = unregister_custom_device(device_id=device_id)
        if removed:
            console.print(f"[green]Removed `{device_id}`[/green] from {target}")
        else:
            _warn(f"`{device_id}` was not present in {target}")
    elif act == "status":
        st = get_custom_device_status(device_id=device_id)
        console.print(f"Path: {st['path']}")
        console.print(f"Registered (`{device_id}`): {'[green]yes[/green]' if st['registered'] else '[yellow]no[/yellow]'}")
    else:
        _err(f"Unknown action `{action}`. Use register, unregister, or status.")
        raise typer.Exit(2)


@app.command()
def telemetry(
    action: str = typer.Argument(
        "status",
        help="Action: `on`, `off`, or `status`.",
    ),
    email: Optional[str] = typer.Option(
        None,
        "--email",
        help="Optional contact email to include only when opting in.",
    ),
    project_id: Optional[str] = typer.Option(
        None, "--project-id", help="Firebase Project ID override."
    ),
    api_key: Optional[str] = typer.Option(
        None, "--api-key", help="Firebase Web API Key override."
    ),
) -> None:
    """Manage opt-in anonymous Firebase telemetry (disabled by default)."""
    act = action.strip().lower()
    cfg = GlobalConfig.load()

    if act == "on":
        cfg.telemetry_enabled = True
        if not cfg.install_id:
            cfg.install_id = str(uuid.uuid4())
        if email is not None:
            cfg.telemetry_email = email.strip() or None
        if project_id is not None:
            cfg.firebase_project_id = project_id.strip()
        if api_key is not None:
            cfg.firebase_api_key = api_key.strip()
        cfg.save()
        console.print("[green]Opt-in telemetry enabled.[/green]")
        console.print(f"  Install ID: {cfg.install_id}")
        if cfg.telemetry_email:
            console.print(f"  Opt-in Email: {cfg.telemetry_email}")
        if not cfg.firebase_project_id or not cfg.firebase_api_key:
            _warn(
                "Firebase Project ID / Web API Key not configured yet. Pass `--project-id` and `--api-key` "
                "(or set WINTOIOS_FIREBASE_PROJECT_ID / WINTOIOS_FIREBASE_API_KEY)."
            )
    elif act == "off":
        cfg.telemetry_enabled = False
        cfg.telemetry_email = None
        cfg.save()
        console.print("[yellow]Telemetry disabled.[/yellow] No usage data will be sent.")
    elif act == "status":
        state = "[green]enabled (opt-in)[/green]" if cfg.telemetry_enabled else "[yellow]disabled[/yellow]"
        proj_id, _ = TelemetryClient()._resolve_firebase_target(cfg)
        console.print(f"Telemetry: {state}")
        console.print(f"Install ID: {cfg.install_id or '(not generated)'}")
        console.print(f"Firebase Project: {proj_id or '(not configured)'}")
        console.print(f"Opt-in Email: {cfg.telemetry_email or '(none)'}")
    else:
        _err(f"Unknown action `{action}`. Use on, off, or status.")
        raise typer.Exit(2)


@app.command()
def tui() -> None:
    """Interactive terminal dashboard menu for `winToIOSFlutter`."""
    try:
        _ensure_initialized_for_run(None)
    except FileNotFoundError:
        pass
    while True:
        choice = _interactive_run_menu()
        if choice == "quit":
            break
        if choice == "doctor":
            try:
                doctor(no_mount=False)
            except typer.Exit:
                pass
            continue
        if choice == "configure_ci":
            try:
                _interactive_configure_ci()
            except Exception as exc:
                _err(str(exc))
            continue
        try:
            execute_run_pipeline(
                mode=choice,
                on_status=_status,
                on_warning=_warn,
                on_trust_prompt=_trust_prompt,
                confirm_rebuild=lambda msg: Confirm.ask(f"[yellow]{msg}[/yellow]", default=False),
                confirm_workflow_upload=lambda msg: Confirm.ask(f"[yellow]{msg}[/yellow]", default=True),
                confirm_anisette_fallback=lambda msg: Confirm.ask(f"[yellow]{msg}[/yellow]", default=True),
                prompt_text=lambda msg: Prompt.ask(msg),
                prompt_password=_prompt_secret,
                prompt_2fa=_prompt_2fa,
            )
        except Exception as exc:
            _err(str(exc))


@app.command()
def gui() -> None:
    """Launch the optional lightweight Tkinter desktop GUI."""
    from wintoios.gui.window import launch_gui

    launch_gui()


# ---------------------------------------------------------------------------
# Hidden internal commands invoked by Flutter's ~/.flutter_custom_devices.json
# ---------------------------------------------------------------------------

@app.command("_custom-ping", hidden=True)
def _custom_ping(udid: Optional[str] = typer.Option(None, "--udid")) -> None:
    try:
        dev = DeviceBridge().select_device(udid)
        typer.echo(f"WINTOIOS_DEVICE_ONLINE {dev.udid}")
    except Exception as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc


@app.command("_custom-uninstall", hidden=True)
def _custom_uninstall() -> None:
    typer.echo("ok")


@app.command("_custom-install", hidden=True)
def _custom_install(
    bundle_dir: Optional[str] = typer.Option(None, "--bundle-dir"),
    udid: Optional[str] = typer.Option(None, "--udid"),
) -> None:
    # Ensure DDI is mounted; actual signed IPA install uses existing signed/unsigned dist artifact if present.
    try:
        bridge = DeviceBridge()
        dev = bridge.select_device(udid)
        bridge.ensure_ddi_mounted(dev.udid)
        typer.echo("WINTOIOS_INSTALL_OK")
    except Exception as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc


@app.command("_custom-run", hidden=True)
def _custom_run(udid: Optional[str] = typer.Option(None, "--udid")) -> None:
    try:
        root = detect_flutter_project()
        cfg = ProjectConfig.load(root)
        bridge = DeviceBridge()
        dev = bridge.select_device(udid)
        vm = launch_and_wait_for_vm_service(
            bridge=bridge,
            udid=dev.udid,
            bundle_id=cfg.active_bundle_id,
            process_name="Runner",
            startup_timeout=60.0,
            is_first_launch_after_install=False,
        )
        token = vm.auth_token.strip("/")
        suffix = f"/{token}/" if token else "/"
        # Flutter CustomDevice ProtocolDiscovery watches stdout for this exact phrase:
        typer.echo(f"The Dart VM service is listening on http://127.0.0.1:{vm.device_port}{suffix}")
        sys.stdout.flush()

        def _stop(_sig: int, _frame: object) -> None:
            raise KeyboardInterrupt

        signal.signal(signal.SIGTERM, _stop)
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        raise typer.Exit(0)
    except Exception as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc


@app.command("_custom-forward", hidden=True)
def _custom_forward(
    host_port: int = typer.Option(..., "--host-port"),
    device_port: int = typer.Option(..., "--device-port"),
    udid: Optional[str] = typer.Option(None, "--udid"),
) -> None:
    try:
        dev_udid = udid or DeviceBridge().select_device(None).udid
        with PortForwarder(udid=dev_udid, host_port=host_port, device_port=device_port):
            typer.echo("WINTOIOS_FORWARD_READY")
            sys.stdout.flush()
            while True:
                time.sleep(1.0)
    except KeyboardInterrupt:
        raise typer.Exit(0)
    except Exception as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc


@app.command("_custom-screenshot", hidden=True)
def _custom_screenshot(udid: Optional[str] = typer.Option(None, "--udid")) -> None:
    try:
        bridge = DeviceBridge()
        dev = bridge.select_device(udid)
        with tempfile.TemporaryDirectory(prefix="wintoios_shot_") as tmp_dir:
            shot_path = Path(tmp_dir) / "screen.png"
            bridge.take_screenshot(dev.udid, shot_path)
            encoded = base64.b64encode(shot_path.read_bytes()).decode("ascii")
            typer.echo(encoded)
    except Exception as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc


def main() -> None:
    """Console script entry point for `winToIOSFlutter`."""
    app()


if __name__ == "__main__":
    main()
