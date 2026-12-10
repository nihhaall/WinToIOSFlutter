"""Shared execution pipelines for `init`, signing, `rebuild`, `fast`, and `install` modes."""

from __future__ import annotations

import getpass
import os
import plistlib
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from wintoios.apple_auth.anisette import AnisetteClient, resolve_working_anisette_url
from wintoios.apple_auth.gsa import AppleGSAClient, GSASession
from wintoios.apple_auth.portal import AppleDeveloperPortalClient
from wintoios.config import (
    DEFAULT_ANISETTE_URL,
    GlobalConfig,
    NativeChangeStatus,
    ProjectConfig,
    check_native_changes,
    compute_native_hash,
    detect_flutter_project,
    detect_ios_bundle_id,
    inspect_ios_info_plist,
    parse_github_remote,
    parse_pubspec_name,
    record_successful_build_state,
)
from wintoios.device_bridge.bridge import DeviceBridge
from wintoios.device_bridge.models import IOSDevice
from wintoios.flutter_attach.attach import attach_and_debug
from wintoios.github_builder.actions import GitHubActionsBuilder, resolve_github_token
from wintoios.github_builder.budget import (
    BUDGET_CAP_GUIDANCE,
    preflight_quota_check,
    record_build_usage,
)
from wintoios.github_builder.codemagic import (
    CodemagicBuilder,
    resolve_codemagic_app_id,
    resolve_codemagic_token,
)
from wintoios.github_builder.snapshot import get_origin_default_branch, get_origin_remote_url
from wintoios.signer.bundle_patch import (
    BundlePatchError,
    build_local_flutter_bundle,
    patch_ipa_flutter_assets,
)
from wintoios.signer.zsign import (
    SignResult,
    clean_dist_directory,
    find_latest_unsigned_ipa,
    inspect_ipa,
    sign_ipa,
)
from wintoios.workflow_templates import (
    load_codemagic_template,
    load_workflow_template,
    write_codemagic_file,
    write_workflow_file,
)


@dataclass(slots=True)
class InitResult:
    project_root: Path
    config_path: Path
    workflow_path: Path
    config: ProjectConfig
    plist_info: dict[str, Any]
    plist_patched: bool = False
    codemagic_path: Path | None = None
    budget_guidance: str = BUDGET_CAP_GUIDANCE


@dataclass(slots=True)
class RunReadiness:
    project_root: Path
    config: ProjectConfig
    device: IOSDevice | None
    native_status: NativeChangeStatus


@dataclass(slots=True)
class SigningCredentials:
    mode: str  # "apple_id" or "p12"
    mobileprovision_path: Path
    p12_path: Path | None = None
    p12_password: str | None = None
    key_pem_path: Path | None = None
    cert_pem_path: Path | None = None
    effective_bundle_id: str | None = None
    is_free_account: bool = False
    notices: list[str] = field(default_factory=list)


def patch_info_plist_bonjour(project_root: Path) -> bool:
    """Add `_dartobservatory._tcp` and `NSLocalNetworkUsageDescription` to `ios/Runner/Info.plist`."""
    plist_path = project_root / "ios" / "Runner" / "Info.plist"
    if not plist_path.is_file():
        return False
    with plist_path.open("rb") as fh:
        data = plistlib.load(fh)
    if not isinstance(data, dict):
        data = {}
    changed = False

    services = data.get("NSBonjourServices")
    if not isinstance(services, list):
        data["NSBonjourServices"] = ["_dartobservatory._tcp"]
        changed = True
    elif "_dartobservatory._tcp" not in services:
        services.append("_dartobservatory._tcp")
        changed = True

    if not data.get("NSLocalNetworkUsageDescription"):
        data["NSLocalNetworkUsageDescription"] = (
            "Allow Flutter debug tools to discover the Dart VM Service on the local network."
        )
        changed = True

    if changed:
        with plist_path.open("wb") as fh:
            plistlib.dump(data, fh)
    return changed


def initialize_project(
    start_dir: Path | None = None,
    *,
    github_repo: str | None = None,
    default_branch: str | None = None,
    provider: str = "github",
    codemagic_app_id: str | None = None,
    codemagic_api_token: str | None = None,
    signing_mode: str = "apple_id",
    apple_id: str | None = None,
    anisette_url: str | None = None,
    p12_path: str | None = None,
    mobileprovision_path: str | None = None,
    patch_plist: bool = True,
) -> InitResult:
    """Initialize `wintoios.json` and `.github/workflows/wintoios-build.yml` in a Flutter repo."""
    project_root = detect_flutter_project(start_dir)
    project_name = parse_pubspec_name(project_root / "pubspec.yaml")
    bundle_id = detect_ios_bundle_id(project_root)

    detected_repo = github_repo or ""
    if not detected_repo:
        origin_url = get_origin_remote_url(project_root)
        if origin_url:
            detected_repo = parse_github_remote(origin_url) or ""

    resolved_branch = default_branch or get_origin_default_branch(project_root) or "main"

    global_cfg = GlobalConfig.load()
    project_key = detected_repo or project_name
    effective_cm_app_id = codemagic_app_id or os.environ.get("CODEMAGIC_APP_ID", "").strip() or None
    if provider == "codemagic":
        changed_global = False
        if effective_cm_app_id:
            global_cfg.codemagic_app_ids[project_key] = effective_cm_app_id
            changed_global = True
        if codemagic_api_token and codemagic_api_token.strip():
            global_cfg.codemagic_api_token = codemagic_api_token.strip()
            changed_global = True
        if changed_global:
            global_cfg.save()

    cfg = ProjectConfig(
        project_name=project_name,
        bundle_id=bundle_id,
        github_repo=detected_repo,
        default_branch=resolved_branch,
        provider=provider,
        codemagic_app_id=effective_cm_app_id,
        signing_mode=signing_mode,
        apple_id=apple_id or global_cfg.apple_id,
        anisette_url=anisette_url or global_cfg.anisette_url or DEFAULT_ANISETTE_URL,
        p12_path=p12_path,
        mobileprovision_path=mobileprovision_path,
    )
    config_path = cfg.save(project_root)
    workflow_path = write_workflow_file(project_root, overwrite=True)
    codemagic_path = (
        write_codemagic_file(project_root, overwrite=True) if provider == "codemagic" else None
    )

    plist_patched = False
    if patch_plist:
        plist_patched = patch_info_plist_bonjour(project_root)
    plist_info = inspect_ios_info_plist(project_root)

    return InitResult(
        project_root=project_root,
        config_path=config_path,
        workflow_path=workflow_path,
        config=cfg,
        plist_info=plist_info,
        plist_patched=plist_patched,
        codemagic_path=codemagic_path,
    )


def inspect_run_readiness(
    project_root: Path | None = None,
    *,
    udid: str | None = None,
) -> RunReadiness:
    """Inspect connected iPhone installation status and native-file hash before choosing mode."""
    root = detect_flutter_project(project_root)
    cfg = ProjectConfig.load(root)
    bridge = DeviceBridge()
    device: IOSDevice | None = None
    installed = False
    try:
        device = bridge.select_device(udid)
        installed = bridge.is_app_installed(device.udid, cfg.active_bundle_id)
    except Exception:
        device = None
        installed = False
    native_status = check_native_changes(root, app_installed=installed)
    return RunReadiness(
        project_root=root,
        config=cfg,
        device=device,
        native_status=native_status,
    )


def resolve_signing_credentials(
    *,
    project_root: Path,
    cfg: ProjectConfig,
    device: IOSDevice,
    apple_id_override: str | None = None,
    anisette_url_override: str | None = None,
    p12_override: Path | None = None,
    p12_password_override: str | None = None,
    mobileprovision_override: Path | None = None,
    prompt_text: Callable[[str], str] | None = None,
    prompt_password: Callable[[str], str] | None = None,
    prompt_2fa: Callable[[], str] | None = None,
    confirm_anisette_fallback: Callable[[str], bool] | None = None,
    on_status: Callable[[str], None] | None = None,
) -> SigningCredentials:
    """Resolve either BYO `.p12` + `.mobileprovision` or automated Free Apple ID credentials."""
    p12_file = p12_override or (Path(cfg.p12_path) if cfg.p12_path else None)
    prov_file = mobileprovision_override or (
        Path(cfg.mobileprovision_path) if cfg.mobileprovision_path else None
    )

    if cfg.signing_mode == "p12" or (p12_file and prov_file):
        if not p12_file or not prov_file:
            raise ValueError(
                "BYO signing mode requires both `--p12` and `--mobileprovision` (or configured in wintoios.json)."
            )
        pwd = (
            p12_password_override
            if p12_password_override is not None
            else os.environ.get(cfg.p12_password_env)
        )
        if pwd is None and prompt_password is not None:
            pwd = prompt_password(f"Password for {p12_file.name} (leave empty if none): ")
        return SigningCredentials(
            mode="p12",
            mobileprovision_path=prov_file.expanduser(),
            p12_path=p12_file.expanduser(),
            p12_password=pwd,
            effective_bundle_id=cfg.active_bundle_id,
            is_free_account=False,
        )

    # Free Apple ID provisioning via GSA SRP + Anisette v3 + QH65B2 Portal
    apple_id = (apple_id_override or cfg.apple_id or GlobalConfig.load().apple_id or "").strip()
    if not apple_id:
        if prompt_text is not None:
            apple_id = prompt_text("Apple ID email").strip()
        elif prompt_password is not None:
            apple_id = input("Apple ID email: ").strip()
    if not apple_id:
        raise ValueError("Apple ID email is required (`--apple-id` or `wintoios.json`).")

    configured_anisette = (
        anisette_url_override
        or os.environ.get("WINTOIOS_ANISETTE_URL", "").strip()
        or cfg.anisette_url
        or DEFAULT_ANISETTE_URL
    )
    anisette_url = resolve_working_anisette_url(
        configured_anisette,
        confirm_public_fallback=confirm_anisette_fallback,
        on_status=on_status,
    )
    notices: list[str] = []

    with AnisetteClient(anisette_url) as anisette:
        session = GSASession.load(apple_id)
        if session is None:
            if on_status:
                on_status(f"Signing in to Apple ID `{apple_id}` via SRP + Anisette ({anisette_url})...")
            password = os.environ.get("WINTOIOS_APPLE_PASSWORD")
            if not password:
                if prompt_password is not None:
                    password = prompt_password(f"Apple ID password for {apple_id}: ")
                else:
                    password = getpass.getpass(f"Apple ID password for {apple_id}: ")
            two_fa = prompt_2fa or (lambda: input("Enter 6-digit Apple 2FA code: ").strip())
            with AppleGSAClient(anisette) as gsa:
                session = gsa.authenticate(
                    apple_id,
                    password,
                    two_factor_callback=two_fa,
                    save_session=True,
                )
        else:
            if on_status:
                on_status(f"Using cached Apple ID session for `{apple_id}`.")

        if on_status:
            on_status("Checking Apple Developer Portal team, device, App ID, certificate, and profile...")
        with AppleDeveloperPortalClient(session, anisette) as portal:
            bundle = portal.ensure_free_provisioning(
                udid=device.udid,
                device_name=device.name,
                bundle_id=cfg.bundle_id,
                app_name=cfg.project_name,
            )

    if bundle.app_id.rewritten:
        notices.append(
            f"Bundle ID `{cfg.bundle_id}` was unavailable on free Apple account; "
            f"rewrote to `{bundle.app_id.effective_bundle_id}`."
        )
    if (
        cfg.effective_bundle_id != bundle.app_id.effective_bundle_id
        or cfg.apple_id != apple_id
        or (not anisette_url_override and cfg.anisette_url != anisette_url)
    ):
        cfg.apple_id = apple_id
        cfg.effective_bundle_id = bundle.app_id.effective_bundle_id
        if not anisette_url_override:
            cfg.anisette_url = anisette_url
            gcfg = GlobalConfig.load()
            gcfg.apple_id = apple_id
            gcfg.anisette_url = anisette_url
            gcfg.save()
        cfg.save(project_root)

    return SigningCredentials(
        mode="apple_id",
        mobileprovision_path=bundle.mobileprovision_path,
        p12_path=bundle.p12_path,
        p12_password=bundle.p12_password,
        key_pem_path=bundle.key_pem_path,
        cert_pem_path=bundle.cert_pem_path,
        effective_bundle_id=bundle.app_id.effective_bundle_id,
        is_free_account=bundle.team.is_free,
        notices=notices,
    )


def ensure_project_ready_for_build(
    root: Path,
    cfg: ProjectConfig,
    *,
    on_status: Callable[[str], None] | None = None,
) -> None:
    """Auto-apply required iOS debug settings & refresh winToIOSFlutter CI templates without affecting Android/existing iOS behavior."""
    if patch_info_plist_bonjour(root) and on_status:
        on_status("Auto-configured ios/Runner/Info.plist with Dart VM Service Bonjour keys.")

    if cfg.provider == "codemagic":
        cm_path = root / "codemagic.yaml"
        latest_cm = load_codemagic_template()
        if not cm_path.is_file():
            write_codemagic_file(root, overwrite=True)
            if on_status:
                on_status("Created missing codemagic.yaml.")
        else:
            existing_cm = cm_path.read_text(encoding="utf-8")
            if "winToIOSFlutter" in existing_cm and existing_cm != latest_cm:
                write_codemagic_file(root, overwrite=True)
                if on_status:
                    on_status("Updated codemagic.yaml to latest winToIOSFlutter template.")
    else:
        wf_path = root / ".github" / "workflows" / cfg.workflow_file
        latest_wf = load_workflow_template()
        if not wf_path.is_file():
            wf_path.parent.mkdir(parents=True, exist_ok=True)
            wf_path.write_text(latest_wf, encoding="utf-8")
            if on_status:
                on_status(f"Created missing .github/workflows/{cfg.workflow_file}.")
        else:
            existing_wf = wf_path.read_text(encoding="utf-8")
            if "winToIOSFlutter" in existing_wf and existing_wf != latest_wf:
                wf_path.write_text(latest_wf, encoding="utf-8")
                if on_status:
                    on_status(
                        f"Updated .github/workflows/{cfg.workflow_file} to latest winToIOSFlutter template."
                    )


def execute_run_pipeline(
    *,
    mode: str,  # "rebuild" | "fast" | "install"
    project_root: Path | None = None,
    udid: str | None = None,
    watch: bool = False,
    use_oslog: bool = False,
    startup_timeout: float = 60.0,
    strip_extensions: bool | None = None,
    sync_bundle: bool = True,
    yes: bool = False,
    apple_id: str | None = None,
    anisette_url: str | None = None,
    p12_path: Path | None = None,
    p12_password: str | None = None,
    mobileprovision_path: Path | None = None,
    on_status: Callable[[str], None] | None = None,
    on_warning: Callable[[str], None] | None = None,
    on_log_line: Callable[[str], None] | None = None,
    on_trust_prompt: Callable[[str], None] | None = None,
    on_auto_reload: Callable[[Path], None] | None = None,
    confirm_rebuild: Callable[[str], bool] | None = None,
    confirm_workflow_upload: Callable[[str], bool] | None = None,
    confirm_anisette_fallback: Callable[[str], bool] | None = None,
    prompt_text: Callable[[str], str] | None = None,
    prompt_password: Callable[[str], str] | None = None,
    prompt_2fa: Callable[[], str] | None = None,
) -> int:
    """Run mode `[1] rebuild`, `[2] fast`, or `[3] install` end-to-end."""
    root = detect_flutter_project(project_root)
    cfg = ProjectConfig.load(root)
    dist_dir = root / cfg.dist_dir
    bridge = DeviceBridge()
    device = bridge.select_device(udid)

    if on_status:
        tunnel_note = " (iOS 17+ RSD userspace tunnel)" if device.requires_tunnel else ""
        on_status(f"Target device: {device.name} ({device.udid}, iOS {device.ios_version}){tunnel_note}")

    if mode == "rebuild" and not yes:
        installed = bridge.is_app_installed(device.udid, cfg.active_bundle_id)
        native_status = check_native_changes(root, app_installed=installed)
        if native_status.can_auto_fast_run:
            warn_msg = (
                "No native changes detected — a macOS rebuild costs ~50–150 billed GitHub minutes. "
                "Continue? [y/N]"
            )
            proceed = confirm_rebuild(warn_msg) if confirm_rebuild else False
            if not proceed:
                if on_status:
                    on_status("Switching to Fast Run (0 CI minutes)...")
                mode = "fast"

    if mode == "fast":
        if on_status:
            on_status("Fast Run: ensuring Developer Disk Image is mounted...")
        bridge.ensure_ddi_mounted(device.udid)
        return attach_and_debug(
            project_root=root,
            bridge=bridge,
            udid=device.udid,
            bundle_id=cfg.active_bundle_id,
            process_name="Runner",
            startup_timeout=startup_timeout,
            is_first_launch_after_install=False,
            watch=watch,
            use_oslog=use_oslog,
            on_log_line=on_log_line,
            on_status=on_status,
            on_trust_prompt=on_trust_prompt,
            on_auto_reload=on_auto_reload,
        )

    native_hash_for_state: str | None = None
    if mode == "rebuild":
        ensure_project_ready_for_build(root, cfg, on_status=on_status)

        if cfg.provider in ("github", "self-hosted") and not cfg.github_repo:
            raise ValueError(
                "`github_repo` is not set in wintoios.json. Add `\"github_repo\": \"owner/repo\"`."
            )

        token_for_quota: str | None = None
        if cfg.provider == "github":
            try:
                token_for_quota = resolve_github_token()
            except Exception:
                token_for_quota = None

        quota = preflight_quota_check(
            provider=cfg.provider,
            repo=cfg.github_repo,
            token=token_for_quota,
            budget_override=cfg.monthly_budget_minutes,
        )
        if quota.warning_level != "ok":
            if on_warning:
                on_warning(quota.message)
        elif on_status:
            on_status(quota.message)

        dist_dir.mkdir(parents=True, exist_ok=True)
        removed = clean_dist_directory(dist_dir, mode="rebuild")
        if removed and on_status:
            on_status(f"Cleaned {len(removed)} stale IPA file(s) from {dist_dir}.")

        native_hash_for_state = compute_native_hash(root)
        build_start = time.monotonic()

        if cfg.provider == "codemagic":
            project_key = cfg.github_repo or cfg.project_name
            try:
                cm_app_id = resolve_codemagic_app_id(cfg.codemagic_app_id, project_key=project_key)
            except Exception:
                if prompt_text is None:
                    raise
                entered_id = prompt_text(
                    "Enter your Codemagic App ID (saved locally for your user): "
                ).strip()
                if not entered_id:
                    raise
                cm_app_id = entered_id
                gcfg = GlobalConfig.load()
                gcfg.codemagic_app_ids[project_key] = cm_app_id
                gcfg.save()

            try:
                cm_token = resolve_codemagic_token()
            except Exception:
                if prompt_password is None:
                    raise
                entered_token = prompt_password("Enter your Codemagic API token: ").strip()
                if not entered_token:
                    raise
                cm_token = entered_token
                gcfg = GlobalConfig.load()
                gcfg.codemagic_api_token = cm_token
                gcfg.save()

            with CodemagicBuilder(
                cm_app_id,
                workflow_id=cfg.codemagic_workflow_id,
                token=cm_token,
            ) as cm_builder:
                build_res = cm_builder.build_remote_ipa(
                    root,
                    dist_dir,
                    app_name=cfg.project_name,
                    on_status=lambda _stage, msg: on_status(msg) if on_status else None,
                )
        else:
            runner_label = "self-hosted" if cfg.provider == "self-hosted" else "macos-latest"
            local_workflow_file = root / ".github" / "workflows" / cfg.workflow_file
            workflow_content = (
                local_workflow_file.read_text(encoding="utf-8")
                if local_workflow_file.is_file()
                else load_workflow_template()
            )
            upload_confirm_cb = confirm_workflow_upload or ((lambda _msg: True) if yes else None)
            with GitHubActionsBuilder(
                cfg.github_repo,
                token=token_for_quota,
                workflow_file=cfg.workflow_file,
                default_branch=cfg.default_branch,
            ) as builder:
                build_res = builder.build_remote_ipa(
                    root,
                    dist_dir,
                    flutter_channel=cfg.flutter_channel,
                    app_name=cfg.project_name,
                    runner_label=runner_label,
                    workflow_content=workflow_content,
                    confirm_workflow_upload=upload_confirm_cb,
                    on_status=lambda _stage, msg: on_status(msg) if on_status else None,
                )
                if (
                    build_res.resolved_default_branch
                    and build_res.resolved_default_branch != cfg.default_branch
                ):
                    cfg.default_branch = build_res.resolved_default_branch
                    cfg.save(root)

        elapsed = time.monotonic() - build_start
        raw_min, billed_min = record_build_usage(
            cfg.provider,
            elapsed,
            repo=cfg.github_repo or cfg.project_name,
        )
        if on_status:
            on_status(
                f"CI build finished in {raw_min}m raw (~{billed_min} billed min on `{cfg.provider}`)."
            )
        unsigned_ipa = build_res.unsigned_ipa_path
    elif mode == "install":
        unsigned_ipa = find_latest_unsigned_ipa(dist_dir)
        if unsigned_ipa is None:
            raise FileNotFoundError(
                f"No unsigned `.ipa` found in {dist_dir}. Run `winToIOSFlutter run --rebuild` first."
            )
        if on_status:
            on_status(f"Using existing unsigned IPA: {unsigned_ipa.name}")
        if sync_bundle and (root / "lib").is_dir():
            if on_status:
                on_status("Syncing latest Dart code & assets locally (`flutter build bundle`, 0 CI min)...")
            try:
                assets_dir = build_local_flutter_bundle(root)
                patch_ipa_flutter_assets(unsigned_ipa=unsigned_ipa, flutter_assets_dir=assets_dir)
            except BundlePatchError as exc:
                if on_warning:
                    on_warning(f"Local bundle sync skipped ({exc}); re-signing cached IPA as-is.")
    else:
        raise ValueError(f"Unsupported run mode: {mode!r}")

    creds = resolve_signing_credentials(
        project_root=root,
        cfg=cfg,
        device=device,
        apple_id_override=apple_id,
        anisette_url_override=anisette_url,
        p12_override=p12_path,
        p12_password_override=p12_password,
        mobileprovision_override=mobileprovision_path,
        prompt_text=prompt_text,
        prompt_password=prompt_password,
        prompt_2fa=prompt_2fa,
        confirm_anisette_fallback=confirm_anisette_fallback or ((lambda _msg: True) if yes else None),
        on_status=on_status,
    )
    for notice in creds.notices:
        if on_warning:
            on_warning(notice)

    should_strip = (
        strip_extensions if strip_extensions is not None else cfg.strip_extensions_on_free
    )
    if on_status:
        on_status(f"Signing `{unsigned_ipa.name}` locally on Windows...")
    sign_res: SignResult = sign_ipa(
        unsigned_ipa=unsigned_ipa,
        mobileprovision_path=creds.mobileprovision_path,
        output_dir=dist_dir,
        p12_path=creds.p12_path,
        p12_password=creds.p12_password,
        key_pem_path=creds.key_pem_path,
        cert_pem_path=creds.cert_pem_path,
        target_bundle_id=creds.effective_bundle_id,
        target_udid=device.udid,
        is_free_account=creds.is_free_account,
        strip_extensions=should_strip,
    )
    for warning in sign_res.warnings:
        if on_warning:
            on_warning(warning)

    if sign_res.effective_bundle_id != cfg.active_bundle_id:
        cfg.effective_bundle_id = sign_res.effective_bundle_id
        cfg.save(root)

    if on_status:
        on_status(
            f"Signed -> {sign_res.signed_ipa_path.name} ({sign_res.signer_tool}, "
            f"bundle={sign_res.effective_bundle_id}). Mounting DDI & installing..."
        )
    bridge.ensure_ddi_mounted(device.udid)
    bridge.install_ipa(device.udid, sign_res.signed_ipa_path)
    record_successful_build_state(
        root,
        native_hash=native_hash_for_state or compute_native_hash(root),
        bundle_id=sign_res.effective_bundle_id,
        udid=device.udid,
    )

    return attach_and_debug(
        project_root=root,
        bridge=bridge,
        udid=device.udid,
        bundle_id=sign_res.effective_bundle_id,
        process_name=sign_res.executable_name,
        startup_timeout=startup_timeout,
        is_first_launch_after_install=True,
        watch=watch,
        use_oslog=use_oslog,
        on_log_line=on_log_line,
        on_status=on_status,
        on_trust_prompt=on_trust_prompt,
        on_auto_reload=on_auto_reload,
    )


def configure_ci_provider(
    project_root: Path | None = None,
    *,
    provider: str,
    codemagic_app_id: str | None = None,
    codemagic_api_token: str | None = None,
) -> ProjectConfig:
    """Update project CI provider (`github`, `codemagic`, `self-hosted`) and save per-user Codemagic keys."""
    root = detect_flutter_project(project_root)
    cfg = ProjectConfig.load(root)
    cfg.provider = provider
    project_key = cfg.github_repo or cfg.project_name

    if provider == "codemagic":
        write_codemagic_file(root, overwrite=False)
        gcfg = GlobalConfig.load()
        changed_global = False
        if codemagic_app_id and codemagic_app_id.strip():
            gcfg.codemagic_app_ids[project_key] = codemagic_app_id.strip()
            changed_global = True
        if codemagic_api_token and codemagic_api_token.strip():
            gcfg.codemagic_api_token = codemagic_api_token.strip()
            changed_global = True
        if changed_global:
            gcfg.save()
    else:
        write_workflow_file(root, overwrite=False)

    cfg.save(root)
    return cfg


def inspect_unsigned_for_custom_install(project_root: Path) -> str:
    """Helper used by custom-device `_custom-run` to read active bundle ID."""
    cfg = ProjectConfig.load(project_root)
    dist_dir = project_root / cfg.dist_dir
    latest = find_latest_unsigned_ipa(dist_dir)
    if latest and not cfg.effective_bundle_id:
        return inspect_ipa(latest).bundle_id
    return cfg.active_bundle_id
