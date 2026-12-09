"""Remote macOS IPA builder using ephemeral Git snapshots and GitHub Actions."""

from __future__ import annotations

from wintoios.github_builder.actions import (
    BuildArtifactResult,
    GitHubActionsBuilder,
    GitHubBuilderError,
    resolve_github_token,
)
from wintoios.github_builder.budget import (
    BUDGET_CAP_GUIDANCE,
    QuotaReport,
    get_monthly_local_usage,
    preflight_quota_check,
    query_github_billing_actions,
    record_build_usage,
)
from wintoios.github_builder.codemagic import CodemagicBuilder, resolve_codemagic_token
from wintoios.github_builder.snapshot import (
    SnapshotError,
    SnapshotRef,
    create_ephemeral_snapshot,
    delete_remote_snapshot,
    get_origin_remote_url,
    push_snapshot,
)

__all__ = [
    "BUDGET_CAP_GUIDANCE",
    "BuildArtifactResult",
    "CodemagicBuilder",
    "GitHubActionsBuilder",
    "GitHubBuilderError",
    "QuotaReport",
    "SnapshotError",
    "SnapshotRef",
    "create_ephemeral_snapshot",
    "delete_remote_snapshot",
    "get_monthly_local_usage",
    "get_origin_remote_url",
    "preflight_quota_check",
    "push_snapshot",
    "query_github_billing_actions",
    "record_build_usage",
    "resolve_codemagic_token",
    "resolve_github_token",
]
