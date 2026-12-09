"""GitHub Actions workflow dispatch, live run monitoring, and artifact download."""

from __future__ import annotations

import base64
import io
import os
import subprocess
import time
import uuid
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from wintoios.github_builder.snapshot import (
    SnapshotRef,
    create_ephemeral_snapshot,
    delete_remote_snapshot,
    push_snapshot,
)
from wintoios.signer.zsign import clean_dist_directory

GITHUB_API_BASE = "https://api.github.com"


class GitHubBuilderError(RuntimeError):
    """Raised when triggering, polling, or downloading a GitHub Actions build fails."""


class WorkflowNotFoundError(GitHubBuilderError):
    """Raised when the workflow file is missing or not dispatchable on the target branch."""


@dataclass(slots=True)
class BuildArtifactResult:
    run_id: str
    workflow_run_id: int
    html_url: str
    unsigned_ipa_path: Path
    resolved_default_branch: str | None = None


def resolve_github_token() -> str:
    """Resolve GitHub auth token from env (`GITHUB_TOKEN`/`GH_TOKEN`) or `gh auth token`."""
    for env_var in ("GITHUB_TOKEN", "GH_TOKEN"):
        val = os.environ.get(env_var, "").strip()
        if val:
            return val

    try:
        proc = subprocess.run(
            ["gh", "auth", "token"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    except FileNotFoundError:
        pass

    raise GitHubBuilderError(
        "No GitHub authentication found. Set GITHUB_TOKEN or log in with `gh auth login`."
    )


class GitHubActionsBuilder:
    """Orchestrates snapshot push -> workflow_dispatch -> log/status polling -> IPA download."""

    def __init__(
        self,
        repo: str,
        *,
        token: str | None = None,
        workflow_file: str = "wintoios-build.yml",
        default_branch: str = "main",
        api_base: str = GITHUB_API_BASE,
        http_client: httpx.Client | None = None,
    ) -> None:
        if "/" not in repo:
            raise GitHubBuilderError(f"Invalid GitHub repository slug: {repo!r} (expected owner/repo)")
        self.repo = repo
        self.token = token or resolve_github_token()
        self.workflow_file = workflow_file
        self.default_branch = default_branch
        self.api_base = api_base.rstrip("/")
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(timeout=60.0, follow_redirects=True)

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> GitHubActionsBuilder:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    def trigger_workflow(
        self,
        *,
        snapshot_ref: str,
        run_id: str,
        flutter_channel: str = "stable",
        app_name: str = "Runner",
        runner_label: str = "macos-latest",
    ) -> None:
        """Dispatch `wintoios-build.yml` via GitHub REST API."""
        url = (
            f"{self.api_base}/repos/{self.repo}/actions/workflows/"
            f"{self.workflow_file}/dispatches"
        )
        payload = {
            "ref": self.default_branch,
            "inputs": {
                "snapshot_ref": snapshot_ref,
                "run_id": run_id,
                "flutter_channel": flutter_channel,
                "app_name": app_name,
                "runner_label": runner_label,
            },
        }
        resp = self._client.post(url, json=payload, headers=self._headers())
        if resp.status_code in (404, 422):
            raise WorkflowNotFoundError(
                f"GitHub workflow `{self.workflow_file}` was not found or cannot be dispatched on "
                f"branch `{self.default_branch}` in `{self.repo}` (HTTP {resp.status_code}).\n"
                f"GitHub Actions requires `.github/workflows/{self.workflow_file}` to be committed on "
                f"`{self.default_branch}` once before it can be triggered.\n"
                f"Fix: git add .github/workflows/{self.workflow_file} && "
                f"git commit -m \"Add winToIOSFlutter build workflow\" && "
                f"git push origin {self.default_branch}"
            )
        if resp.status_code >= 400:
            raise GitHubBuilderError(
                f"Failed to dispatch GitHub Actions workflow (HTTP {resp.status_code}): {resp.text}"
            )

    def find_dispatched_run(
        self,
        *,
        run_id: str,
        dispatched_after: datetime,
        timeout_seconds: float = 90.0,
        poll_interval: float = 3.0,
    ) -> dict[str, Any]:
        """Locate the GitHub workflow run corresponding to `run_id`."""
        url = f"{self.api_base}/repos/{self.repo}/actions/workflows/{self.workflow_file}/runs"
        expected_name = f"winToIOS Build [{run_id}]"
        deadline = time.monotonic() + timeout_seconds

        while time.monotonic() < deadline:
            resp = self._client.get(
                url,
                params={"event": "workflow_dispatch", "per_page": 15},
                headers=self._headers(),
            )
            resp.raise_for_status()
            runs = resp.json().get("workflow_runs") or []
            for run in runs:
                name = str(run.get("name") or run.get("display_title") or "")
                if name == expected_name or run_id in name:
                    return run

            # Fallback if run-name isn't populated yet: match timestamp window
            for run in runs:
                created_raw = run.get("created_at")
                if not created_raw:
                    continue
                created = datetime.fromisoformat(str(created_raw).replace("Z", "+00:00"))
                if created >= dispatched_after:
                    return run

            time.sleep(poll_interval)

        raise GitHubBuilderError(
            f"Timed out waiting for GitHub Actions run `{expected_name}` to appear."
        )

    def wait_for_run(
        self,
        workflow_run_id: int,
        *,
        on_status: Callable[[str, str], None] | None = None,
        timeout_seconds: float = 2700.0,
        poll_interval: float = 6.0,
    ) -> dict[str, Any]:
        """Poll a workflow run until completion, streaming current step status."""
        run_url = f"{self.api_base}/repos/{self.repo}/actions/runs/{workflow_run_id}"
        jobs_url = f"{run_url}/jobs"
        deadline = time.monotonic() + timeout_seconds
        last_key = ""

        while time.monotonic() < deadline:
            resp = self._client.get(run_url, headers=self._headers())
            resp.raise_for_status()
            run_data = resp.json()
            status = str(run_data.get("status") or "unknown")
            conclusion = str(run_data.get("conclusion") or "")

            step_desc = status
            if status in {"queued", "in_progress"}:
                try:
                    jobs_resp = self._client.get(jobs_url, headers=self._headers())
                    if jobs_resp.status_code == 200:
                        jobs = jobs_resp.json().get("jobs") or []
                        for job in jobs:
                            active_steps = [
                                s["name"]
                                for s in (job.get("steps") or [])
                                if s.get("status") == "in_progress"
                            ]
                            if active_steps:
                                step_desc = f"{status}: {active_steps[-1]}"
                                break
                except httpx.HTTPError:
                    pass

            state_key = f"{status}:{step_desc}"
            if on_status and state_key != last_key:
                on_status(status, step_desc)
                last_key = state_key

            if status == "completed":
                if conclusion != "success":
                    html_url = run_data.get("html_url", "")
                    raise GitHubBuilderError(
                        f"Remote macOS build failed with conclusion={conclusion!r}.\n"
                        f"Inspect logs: {html_url}"
                    )
                return run_data

            time.sleep(poll_interval)

        raise GitHubBuilderError(f"GitHub Actions build #{workflow_run_id} timed out.")

    def download_unsigned_ipa(
        self,
        workflow_run_id: int,
        dist_dir: Path,
        *,
        artifact_name: str = "wintoios-unsigned-ipa",
    ) -> Path:
        """Clean old IPAs in `dist/`, download the artifact ZIP, and extract `*-unsigned.ipa`."""
        artifacts_url = (
            f"{self.api_base}/repos/{self.repo}/actions/runs/{workflow_run_id}/artifacts"
        )
        resp = self._client.get(artifacts_url, headers=self._headers())
        resp.raise_for_status()
        artifacts = resp.json().get("artifacts") or []
        target = next((a for a in artifacts if a.get("name") == artifact_name), None)
        if target is None and artifacts:
            target = artifacts[0]
        if target is None:
            raise GitHubBuilderError(
                f"No build artifact `{artifact_name}` found on workflow run #{workflow_run_id}."
            )

        archive_url = str(target["archive_download_url"])
        dl_resp = self._client.get(archive_url, headers=self._headers())
        dl_resp.raise_for_status()

        dist_dir.mkdir(parents=True, exist_ok=True)
        clean_dist_directory(dist_dir, mode="rebuild")

        extracted_path: Path | None = None
        with zipfile.ZipFile(io.BytesIO(dl_resp.content)) as zf:
            ipa_members = [m for m in zf.namelist() if m.lower().endswith(".ipa")]
            if not ipa_members:
                raise GitHubBuilderError(
                    f"Artifact `{target.get('name')}` did not contain an .ipa file."
                )
            member = ipa_members[0]
            out_name = Path(member).name
            extracted_path = dist_dir / out_name
            extracted_path.write_bytes(zf.read(member))

        return extracted_path

    def delete_ref_via_api(self, snapshot_ref: str) -> bool:
        api_ref = snapshot_ref.removeprefix("refs/")
        url = f"{self.api_base}/repos/{self.repo}/git/refs/{api_ref}"
        try:
            resp = self._client.delete(url, headers=self._headers())
            return resp.status_code in (200, 204, 422, 404)
        except httpx.HTTPError:
            return False

    def get_remote_default_branch(self) -> str | None:
        """Query GitHub API for the repository's actual default branch."""
        url = f"{self.api_base}/repos/{self.repo}"
        try:
            resp = self._client.get(url, headers=self._headers())
            if resp.status_code == 200:
                branch = resp.json().get("default_branch")
                return str(branch) if branch else None
        except httpx.HTTPError:
            pass
        return None

    def _get_workflow_file_sha(self, branch: str) -> str | None:
        url = (
            f"{self.api_base}/repos/{self.repo}/contents/"
            f".github/workflows/{self.workflow_file}"
        )
        resp = self._client.get(url, params={"ref": branch}, headers=self._headers())
        if resp.status_code == 200:
            sha = resp.json().get("sha")
            return str(sha) if sha else None
        return None

    def workflow_exists_on_branch(self, branch: str | None = None) -> bool:
        """Return True if `.github/workflows/<workflow_file>` exists on `branch` on GitHub."""
        target_branch = branch or self.default_branch
        try:
            return self._get_workflow_file_sha(target_branch) is not None
        except httpx.HTTPError:
            return False

    def upload_workflow_file(self, content: str, *, branch: str | None = None) -> None:
        """Create or update `.github/workflows/<workflow_file>` on `branch` via GitHub Contents API."""
        target_branch = branch or self.default_branch
        url = (
            f"{self.api_base}/repos/{self.repo}/contents/"
            f".github/workflows/{self.workflow_file}"
        )
        payload: dict[str, Any] = {
            "message": f"chore: add {self.workflow_file} for winToIOSFlutter",
            "content": base64.b64encode(content.encode("utf-8")).decode("ascii"),
            "branch": target_branch,
        }
        existing_sha = self._get_workflow_file_sha(target_branch)
        if existing_sha:
            payload["sha"] = existing_sha

        resp = self._client.put(url, json=payload, headers=self._headers())
        if resp.status_code >= 400:
            detail = resp.text
            scope_hint = ""
            if "workflow" in detail.lower() or resp.status_code in (403, 404):
                scope_hint = (
                    "\nNote: Uploading `.github/workflows/*` via API requires the `workflow` token scope "
                    "(run `gh auth refresh -s workflow`), or push it manually with:\n"
                    f"  git add .github/workflows/{self.workflow_file} && "
                    f"git commit -m \"Add winToIOSFlutter build workflow\" && "
                    f"git push origin {target_branch}"
                )
            raise GitHubBuilderError(
                f"Failed to upload `.github/workflows/{self.workflow_file}` to `{target_branch}` "
                f"(HTTP {resp.status_code}): {detail}{scope_hint}"
            )

    def _trigger_with_bootstrap(
        self,
        *,
        snapshot_ref: str,
        run_id: str,
        flutter_channel: str,
        app_name: str,
        runner_label: str,
        workflow_content: str | None,
        confirm_workflow_upload: Callable[[str], bool] | None,
        on_status: Callable[[str, str], None] | None,
    ) -> None:
        try:
            self.trigger_workflow(
                snapshot_ref=snapshot_ref,
                run_id=run_id,
                flutter_channel=flutter_channel,
                app_name=app_name,
                runner_label=runner_label,
            )
            return
        except WorkflowNotFoundError as exc:
            remote_default = self.get_remote_default_branch()
            if (
                remote_default
                and remote_default != self.default_branch
                and self.workflow_exists_on_branch(remote_default)
            ):
                if on_status:
                    on_status(
                        "dispatch",
                        f"Detected GitHub default branch `{remote_default}` (was `{self.default_branch}`); retrying...",
                    )
                self.default_branch = remote_default
                self.trigger_workflow(
                    snapshot_ref=snapshot_ref,
                    run_id=run_id,
                    flutter_channel=flutter_channel,
                    app_name=app_name,
                    runner_label=runner_label,
                )
                return

            if workflow_content is None or confirm_workflow_upload is None:
                raise exc

            target_branch = remote_default or self.default_branch
            prompt_msg = (
                f"`.github/workflows/{self.workflow_file}` is not on `{target_branch}` in `{self.repo}` yet "
                "(GitHub Actions requires it once on the default branch).\n"
                f"Upload `.github/workflows/{self.workflow_file}` to `{target_branch}` on GitHub now and continue?"
            )
            if not confirm_workflow_upload(prompt_msg):
                raise exc

            if on_status:
                on_status(
                    "dispatch",
                    f"Uploading `.github/workflows/{self.workflow_file}` to `{target_branch}`...",
                )
            self.upload_workflow_file(workflow_content, branch=target_branch)
            self.default_branch = target_branch

            # GitHub Actions can take 1-2 seconds to register a newly committed workflow file.
            last_err: WorkflowNotFoundError | None = None
            for attempt in range(4):
                if attempt > 0:
                    time.sleep(2.0)
                try:
                    self.trigger_workflow(
                        snapshot_ref=snapshot_ref,
                        run_id=run_id,
                        flutter_channel=flutter_channel,
                        app_name=app_name,
                        runner_label=runner_label,
                    )
                    return
                except WorkflowNotFoundError as retry_exc:
                    last_err = retry_exc
            if last_err is not None:
                raise last_err

    def build_remote_ipa(
        self,
        project_root: Path,
        dist_dir: Path,
        *,
        flutter_channel: str = "stable",
        app_name: str = "Runner",
        runner_label: str = "macos-latest",
        workflow_content: str | None = None,
        confirm_workflow_upload: Callable[[str], bool] | None = None,
        on_status: Callable[[str, str], None] | None = None,
    ) -> BuildArtifactResult:
        """Full snapshot -> trigger -> wait -> download -> cleanup pipeline."""
        run_id = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S") + "-" + uuid.uuid4().hex[:6]
        snapshot: SnapshotRef | None = None
        try:
            if on_status:
                on_status("snapshot", "Creating ephemeral working-tree snapshot...")
            snapshot = create_ephemeral_snapshot(project_root, run_id)
            push_snapshot(project_root, snapshot)

            dispatched_at = datetime.now(timezone.utc)
            if on_status:
                on_status("dispatch", f"Triggering {self.workflow_file} on {runner_label}...")
            self._trigger_with_bootstrap(
                snapshot_ref=snapshot.ref_name,
                run_id=run_id,
                flutter_channel=flutter_channel,
                app_name=app_name,
                runner_label=runner_label,
                workflow_content=workflow_content,
                confirm_workflow_upload=confirm_workflow_upload,
                on_status=on_status,
            )

            run_obj = self.find_dispatched_run(run_id=run_id, dispatched_after=dispatched_at)
            wf_run_id = int(run_obj["id"])
            html_url = str(run_obj.get("html_url") or "")
            if on_status:
                on_status("running", f"Build queued: {html_url}")

            self.wait_for_run(wf_run_id, on_status=on_status)

            if on_status:
                on_status("download", "Downloading unsigned Debug IPA artifact...")
            unsigned_ipa = self.download_unsigned_ipa(wf_run_id, dist_dir)
            return BuildArtifactResult(
                run_id=run_id,
                workflow_run_id=wf_run_id,
                html_url=html_url,
                unsigned_ipa_path=unsigned_ipa,
                resolved_default_branch=self.default_branch,
            )
        finally:
            if snapshot is not None:
                deleted = delete_remote_snapshot(project_root, snapshot)
                if not deleted:
                    self.delete_ref_via_api(snapshot.ref_name)
