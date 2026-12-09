"""Codemagic REST API builder (500 free macOS minutes/month with 1x multiplier)."""

from __future__ import annotations

import os
import time
import uuid
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from wintoios.config import GlobalConfig
from wintoios.github_builder.actions import BuildArtifactResult, GitHubBuilderError
from wintoios.github_builder.snapshot import (
    SnapshotRef,
    create_ephemeral_snapshot,
    delete_remote_snapshot,
    push_snapshot,
)
from wintoios.signer.zsign import clean_dist_directory

CODEMAGIC_API_BASE = "https://api.codemagic.io"


def resolve_codemagic_token() -> str:
    token = os.environ.get("CODEMAGIC_API_TOKEN", "").strip()
    if token:
        return token
    saved = (GlobalConfig.load().codemagic_api_token or "").strip()
    if saved:
        return saved
    raise GitHubBuilderError(
        "Codemagic API token is not configured. Set `CODEMAGIC_API_TOKEN` or configure it in `winToIOSFlutter run` -> [4]."
    )


def resolve_codemagic_app_id(
    cfg_app_id: str | None = None,
    *,
    project_key: str | None = None,
) -> str:
    """Resolve Codemagic App ID: `CODEMAGIC_APP_ID` env -> per-user GlobalConfig -> `wintoios.json`."""
    env_id = os.environ.get("CODEMAGIC_APP_ID", "").strip()
    if env_id:
        return env_id
    if project_key:
        global_id = GlobalConfig.load().codemagic_app_ids.get(project_key, "").strip()
        if global_id:
            return global_id
    if cfg_app_id and cfg_app_id.strip():
        return cfg_app_id.strip()
    raise GitHubBuilderError(
        "Codemagic App ID is not configured. Set `CODEMAGIC_APP_ID` env var, "
        "run `winToIOSFlutter init --provider codemagic`, or set `codemagic_app_id` in wintoios.json."
    )


class CodemagicBuilder:
    """Dispatches `codemagic.yaml` builds on temporary snapshot refs and downloads `.ipa`."""

    def __init__(
        self,
        app_id: str,
        *,
        workflow_id: str = "wintoios-ios-debug",
        token: str | None = None,
        api_base: str = CODEMAGIC_API_BASE,
        http_client: httpx.Client | None = None,
    ) -> None:
        if not app_id:
            raise GitHubBuilderError(
                "Codemagic App ID is not configured. Set `CODEMAGIC_APP_ID` env var or "
                "`codemagic_app_id` in wintoios.json."
            )
        self.app_id = app_id
        self.workflow_id = workflow_id
        self.token = token or resolve_codemagic_token()
        self.api_base = api_base.rstrip("/")
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(timeout=60.0, follow_redirects=True)

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> CodemagicBuilder:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _headers(self) -> dict[str, str]:
        return {
            "x-auth-token": self.token,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def trigger_build(self, branch_or_ref: str) -> str:
        resp = self._client.post(
            f"{self.api_base}/builds",
            headers=self._headers(),
            json={
                "appId": self.app_id,
                "workflowId": self.workflow_id,
                "branch": branch_or_ref,
            },
        )
        if resp.status_code in (401, 403):
            raise GitHubBuilderError(
                f"Failed to start Codemagic build (HTTP {resp.status_code}, appId={self.app_id!r}): {resp.text}\n"
                "Verify that your Codemagic App ID and API token match the same Codemagic account/team.\n"
                "Fix: Clear any stale `$env:CODEMAGIC_APP_ID` / `$env:CODEMAGIC_API_TOKEN` in PowerShell, "
                "then run `winToIOSFlutter run` -> [4] Configure CI Provider & Keys."
            )
        if resp.status_code >= 400:
            raise GitHubBuilderError(
                f"Failed to start Codemagic build (HTTP {resp.status_code}): {resp.text}"
            )
        build_id = resp.json().get("buildId")
        if not build_id:
            raise GitHubBuilderError("Codemagic response did not contain `buildId`.")
        return str(build_id)

    def _format_failure_details(
        self,
        build_id: str,
        status: str,
        data: dict[str, Any],
        build: dict[str, Any],
    ) -> str:
        build_url = f"https://codemagic.io/app/{self.app_id}/build/{build_id}"
        lines = [f"Codemagic build {build_id} ended with status={status!r}."]

        top_msg = str(build.get("message") or data.get("message") or "").strip()
        if top_msg:
            lines.append(f"Message: {top_msg}")

        actions = build.get("buildActions") or data.get("buildActions") or []
        if not actions:
            try:
                act_resp = self._client.get(
                    f"{self.api_base}/builds/{build_id}/actions",
                    headers=self._headers(),
                )
                if act_resp.status_code == 200:
                    act_json = act_resp.json()
                    if isinstance(act_json, list):
                        actions = act_json
                    elif isinstance(act_json, dict):
                        actions = act_json.get("buildActions") or act_json.get("actions") or []
            except httpx.HTTPError:
                actions = []

        failed_action = next(
            (
                a
                for a in actions
                if isinstance(a, dict) and str(a.get("status") or "").lower() in {"failed", "error", "timed_out"}
            ),
            None,
        )
        if failed_action:
            step_name = str(failed_action.get("name") or "unknown step")
            step_msg = str(failed_action.get("message") or "").strip()
            lines.append(f"Failed step: {step_name}" + (f" — {step_msg}" if step_msg else ""))
            log_url = str(failed_action.get("logUrl") or "").strip()
            if log_url:
                try:
                    log_resp = self._client.get(log_url, headers={"x-auth-token": self.token})
                    if log_resp.status_code == 200 and log_resp.text.strip():
                        tail = [ln for ln in log_resp.text.splitlines() if ln.strip()][-20:]
                        if tail:
                            lines.append("Last log lines:\n" + "\n".join(f"  {ln}" for ln in tail))
                except httpx.HTTPError:
                    pass

        lines.append(f"Inspect logs: {build_url}")
        return "\n".join(lines)

    def wait_for_build(
        self,
        build_id: str,
        *,
        on_status: Callable[[str, str], None] | None = None,
        timeout_seconds: float = 1500.0,
        poll_interval: float = 6.0,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + timeout_seconds
        last_key = ""
        while time.monotonic() < deadline:
            resp = self._client.get(f"{self.api_base}/builds/{build_id}", headers=self._headers())
            resp.raise_for_status()
            data = resp.json()
            build = data.get("build") or data
            status = str(build.get("status") or "unknown").lower()

            active_step = ""
            for action in build.get("buildActions") or data.get("buildActions") or []:
                if isinstance(action, dict) and str(action.get("status") or "").lower() == "building":
                    active_step = str(action.get("name") or "").strip()
                    break

            state_key = f"{status}:{active_step}"
            if on_status and state_key != last_key:
                msg = f"Codemagic build {build_id}: {status}" + (f" ({active_step})" if active_step else "")
                on_status(status, msg)
                last_key = state_key
            if status in {"finished", "succeeded"}:
                return build
            if status in {"failed", "canceled", "cancelled", "timeout"}:
                raise GitHubBuilderError(self._format_failure_details(build_id, status, data, build))
            time.sleep(poll_interval)
        raise GitHubBuilderError(
            f"Codemagic build {build_id} timed out.\n"
            f"Inspect logs: https://codemagic.io/app/{self.app_id}/build/{build_id}"
        )

    def download_unsigned_ipa(self, build_data: dict[str, Any], dist_dir: Path, app_name: str) -> Path:
        artefacts = build_data.get("artefacts") or []
        ipa_art = next(
            (a for a in artefacts if str(a.get("name", "")).lower().endswith(".ipa")),
            None,
        )
        if ipa_art is None or not ipa_art.get("url"):
            raise GitHubBuilderError("Codemagic build did not produce an `.ipa` artefact.")

        resp = self._client.get(str(ipa_art["url"]), headers={"x-auth-token": self.token})
        resp.raise_for_status()
        dist_dir.mkdir(parents=True, exist_ok=True)
        clean_dist_directory(dist_dir, mode="rebuild")
        out_path = dist_dir / f"{app_name}-unsigned.ipa"
        out_path.write_bytes(resp.content)
        return out_path

    def build_remote_ipa(
        self,
        project_root: Path,
        dist_dir: Path,
        *,
        app_name: str = "Runner",
        on_status: Callable[[str, str], None] | None = None,
    ) -> BuildArtifactResult:
        run_id = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S") + "-" + uuid.uuid4().hex[:6]
        snapshot: SnapshotRef | None = None
        try:
            if on_status:
                on_status("snapshot", "Creating ephemeral working-tree snapshot for Codemagic...")
            snapshot = create_ephemeral_snapshot(project_root, run_id)
            # Codemagic builds branch refs directly under refs/heads/*
            branch_ref = f"refs/heads/_wintoios-cm-{run_id}"
            cm_snapshot = SnapshotRef(
                commit_sha=snapshot.commit_sha,
                ref_name=branch_ref,
                remote=snapshot.remote,
            )
            snapshot = cm_snapshot
            push_snapshot(project_root, snapshot)

            build_id = self.trigger_build(f"_wintoios-cm-{run_id}")
            build_url = f"https://codemagic.io/app/{self.app_id}/build/{build_id}"
            if on_status:
                on_status("running", f"Codemagic build started: {build_url}")
            build_data = self.wait_for_build(build_id, on_status=on_status)

            if on_status:
                on_status("download", "Downloading unsigned IPA from Codemagic...")
            unsigned_ipa = self.download_unsigned_ipa(build_data, dist_dir, app_name)
            return BuildArtifactResult(
                run_id=run_id,
                workflow_run_id=0,
                html_url=f"https://codemagic.io/app/{self.app_id}/build/{build_id}",
                unsigned_ipa_path=unsigned_ipa,
            )
        finally:
            if snapshot is not None:
                delete_remote_snapshot(project_root, snapshot)
