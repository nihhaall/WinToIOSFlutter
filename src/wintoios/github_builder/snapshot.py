"""Create and push ephemeral git working-tree snapshots without polluting `main`."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path


class SnapshotError(RuntimeError):
    """Raised when creating or pushing an ephemeral git snapshot fails."""


@dataclass(slots=True)
class SnapshotRef:
    commit_sha: str
    ref_name: str
    remote: str = "origin"


def _run_git(
    args: list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=merged_env,
        capture_output=True,
        text=True,
        check=False,
    )
    if check and proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        raise SnapshotError(f"git {' '.join(args)} failed: {detail}")
    return proc


def get_origin_remote_url(project_root: Path, remote: str = "origin") -> str | None:
    """Return URL of the configured git remote, or `None` if absent."""
    proc = _run_git(["remote", "get-url", remote], cwd=project_root, check=False)
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def get_origin_default_branch(project_root: Path, remote: str = "origin") -> str | None:
    """Return the local cached default branch for `remote` (e.g. `main` or `master`), if known."""
    proc = _run_git(["symbolic-ref", f"refs/remotes/{remote}/HEAD"], cwd=project_root, check=False)
    if proc.returncode != 0:
        return None
    ref = proc.stdout.strip()
    prefix = f"refs/remotes/{remote}/"
    if ref.startswith(prefix):
        return ref[len(prefix) :] or None
    return None


def create_ephemeral_snapshot(
    project_root: Path,
    run_id: str,
    *,
    remote: str = "origin",
    exclude_paths: tuple[str, ...] = ("dist",),
) -> SnapshotRef:
    """Capture tracked + untracked working-tree changes in a temporary git commit.

    Uses an isolated `GIT_INDEX_FILE` so the repository's real index, working tree,
    and active branch (`main`, etc.) remain completely untouched.
    """
    git_dir_proc = _run_git(["rev-parse", "--git-dir"], cwd=project_root, check=False)
    if git_dir_proc.returncode != 0:
        raise SnapshotError(f"{project_root} is not a git repository. Run `git init` first.")

    head_proc = _run_git(["rev-parse", "--verify", "HEAD"], cwd=project_root, check=False)
    head_sha = head_proc.stdout.strip() if head_proc.returncode == 0 else None

    with tempfile.TemporaryDirectory(prefix="wintoios_git_idx_") as tmp_dir:
        temp_index = Path(tmp_dir) / "index"
        real_index = project_root / ".git" / "index"
        if real_index.is_file():
            shutil.copy2(real_index, temp_index)

        git_env = {"GIT_INDEX_FILE": str(temp_index)}
        if head_sha and not temp_index.is_file():
            _run_git(["read-tree", head_sha], cwd=project_root, env=git_env)

        _run_git(["add", "-A"], cwd=project_root, env=git_env)

        for excl in exclude_paths:
            _run_git(
                ["rm", "-rf", "--cached", "--ignore-unmatch", "--", excl],
                cwd=project_root,
                env=git_env,
                check=False,
            )

        tree_sha = _run_git(["write-tree"], cwd=project_root, env=git_env).stdout.strip()
        commit_args = ["commit-tree", tree_sha]
        if head_sha:
            commit_args.extend(["-p", head_sha])
        commit_args.extend(["-m", f"winToIOSFlutter ephemeral snapshot {run_id}"])

        commit_sha = _run_git(commit_args, cwd=project_root, env=git_env).stdout.strip()

    ref_name = f"refs/wintoios/snap-{run_id}"
    return SnapshotRef(commit_sha=commit_sha, ref_name=ref_name, remote=remote)


def push_snapshot(project_root: Path, snapshot: SnapshotRef) -> None:
    """Push the ephemeral commit to its isolated `refs/wintoios/*` ref."""
    _run_git(
        ["push", "--no-verify", snapshot.remote, f"{snapshot.commit_sha}:{snapshot.ref_name}"],
        cwd=project_root,
    )


def delete_remote_snapshot(project_root: Path, snapshot: SnapshotRef) -> bool:
    """Best-effort deletion of the remote temporary snapshot ref."""
    proc = _run_git(
        ["push", "--no-verify", snapshot.remote, f":{snapshot.ref_name}"],
        cwd=project_root,
        check=False,
    )
    return proc.returncode == 0
