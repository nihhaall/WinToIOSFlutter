"""GitHub Actions / Codemagic quota pre-flight checks and local CI minute tracking."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from wintoios.config import (
    DEFAULT_CODEMAGIC_FREE_MINUTES,
    DEFAULT_GITHUB_FREE_MINUTES,
    get_usage_file_path,
)

GITHUB_API_BASE = "https://api.github.com"

PROVIDER_MULTIPLIERS: dict[str, int] = {
    "github": 10,  # macos-latest 10x multiplier
    "codemagic": 1,  # 500 real macOS min/month, no 10x multiplier
    "self-hosted": 0,  # 0 billed minutes
}

PROVIDER_DEFAULT_LIMITS: dict[str, int] = {
    "github": DEFAULT_GITHUB_FREE_MINUTES,
    "codemagic": DEFAULT_CODEMAGIC_FREE_MINUTES,
    "self-hosted": 0,
}

BUDGET_CAP_GUIDANCE = (
    "Keep a $0 Actions spending budget cap in GitHub Billing settings "
    "(Settings -> Billing and plans -> Budgets and alerts) so macOS 10x minute "
    "overages are blocked automatically instead of billed."
)


@dataclass(slots=True)
class QuotaReport:
    provider: str
    month_key: str
    used_billed_minutes: int
    limit_minutes: int
    multiplier: int
    source: str  # "github_api" | "local_estimate" | "unlimited"
    percent_used: float
    warning_level: str  # "ok" | "warn_75" | "warn_90" | "exceeded"
    message: str


def current_month_key(now: datetime | None = None) -> str:
    ref = now or datetime.now(timezone.utc)
    return ref.strftime("%Y-%m")


def _load_usage_store(path: Path | None = None) -> dict[str, Any]:
    target = path or get_usage_file_path()
    if not target.is_file():
        return {"months": {}}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("months"), dict):
            return data
    except (json.JSONDecodeError, OSError):
        pass
    return {"months": {}}


def _save_usage_store(store: dict[str, Any], path: Path | None = None) -> Path:
    target = path or get_usage_file_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(store, indent=2) + "\n", encoding="utf-8")
    return target


def get_monthly_local_usage(
    provider: str,
    *,
    month_key: str | None = None,
    usage_path: Path | None = None,
) -> tuple[int, int]:
    """Return `(raw_minutes, billed_minutes)` recorded locally for `provider` this month."""
    key = month_key or current_month_key()
    store = _load_usage_store(usage_path)
    month_data = store.get("months", {}).get(key, {})
    prov_data = month_data.get(provider, {}) if isinstance(month_data, dict) else {}
    return int(prov_data.get("raw_minutes", 0)), int(prov_data.get("billed_minutes", 0))


def record_build_usage(
    provider: str,
    elapsed_seconds: float,
    *,
    repo: str = "",
    month_key: str | None = None,
    usage_path: Path | None = None,
) -> tuple[int, int]:
    """Record a completed CI build in `%LOCALAPPDATA%\\winToIOSFlutter\\usage.json`."""
    key = month_key or current_month_key()
    multiplier = PROVIDER_MULTIPLIERS.get(provider, 10)
    raw_minutes = max(1, math.ceil(max(1.0, elapsed_seconds) / 60.0))
    billed_minutes = raw_minutes * multiplier

    store = _load_usage_store(usage_path)
    months = store.setdefault("months", {})
    month_entry = months.setdefault(key, {})
    prov_entry = month_entry.setdefault(
        provider,
        {"raw_minutes": 0, "billed_minutes": 0, "build_count": 0, "history": []},
    )
    prov_entry["raw_minutes"] = int(prov_entry.get("raw_minutes", 0)) + raw_minutes
    prov_entry["billed_minutes"] = int(prov_entry.get("billed_minutes", 0)) + billed_minutes
    prov_entry["build_count"] = int(prov_entry.get("build_count", 0)) + 1
    history = prov_entry.setdefault("history", [])
    history.append(
        {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "repo": repo,
            "raw_minutes": raw_minutes,
            "billed_minutes": billed_minutes,
        }
    )
    # Cap stored history to last 50 entries per month/provider
    if len(history) > 50:
        prov_entry["history"] = history[-50:]

    _save_usage_store(store, usage_path)
    return raw_minutes, billed_minutes


def query_github_billing_actions(
    owner: str,
    token: str,
    *,
    api_base: str = GITHUB_API_BASE,
    http_client: httpx.Client | None = None,
) -> dict[str, Any] | None:
    """Query GitHub Actions billing usage when token scope allows; returns `None` if unavailable."""
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    owns_client = http_client is None
    client = http_client or httpx.Client(timeout=10.0)
    try:
        for path in (
            f"/users/{owner}/settings/billing/actions",
            f"/orgs/{owner}/settings/billing/actions",
        ):
            try:
                resp = client.get(f"{api_base.rstrip('/')}{path}", headers=headers)
            except httpx.HTTPError:
                return None
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, dict) and "included_minutes" in data:
                    return data
            if resp.status_code in (401, 403):
                # Token lacks billing scope; do not fail builds
                return None
        return None
    finally:
        if owns_client:
            client.close()


def preflight_quota_check(
    *,
    provider: str,
    repo: str = "",
    token: str | None = None,
    budget_override: int | None = None,
    month_key: str | None = None,
    usage_path: Path | None = None,
    api_base: str = GITHUB_API_BASE,
    http_client: httpx.Client | None = None,
) -> QuotaReport:
    """Run pre-flight CI quota & budget check before triggering a remote macOS build."""
    key = month_key or current_month_key()
    multiplier = PROVIDER_MULTIPLIERS.get(provider, 10)

    if provider == "self-hosted":
        return QuotaReport(
            provider=provider,
            month_key=key,
            used_billed_minutes=0,
            limit_minutes=0,
            multiplier=0,
            source="unlimited",
            percent_used=0.0,
            warning_level="ok",
            message="Provider `self-hosted`: 0 billed CI minutes (no 10x multiplier).",
        )

    _, local_billed = get_monthly_local_usage(provider, month_key=key, usage_path=usage_path)
    used_billed = local_billed
    limit_minutes = (
        budget_override
        if budget_override and budget_override > 0
        else PROVIDER_DEFAULT_LIMITS.get(provider, DEFAULT_GITHUB_FREE_MINUTES)
    )
    source = "local_estimate"

    if provider == "github" and repo and token and "/" in repo:
        owner = repo.split("/", 1)[0]
        billing = query_github_billing_actions(
            owner, token, api_base=api_base, http_client=http_client
        )
        if billing is not None:
            api_used = int(billing.get("total_minutes_used", 0))
            api_limit = int(billing.get("included_minutes", limit_minutes))
            if api_limit > 0:
                limit_minutes = budget_override or api_limit
            used_billed = max(api_used, local_billed)
            source = "github_api"

    percent = (used_billed / limit_minutes * 100.0) if limit_minutes > 0 else 0.0
    if percent >= 100.0:
        level = "exceeded"
        advice = (
            f"CI quota warning ({percent:.0f}%: {used_billed}/{limit_minutes} billed min used in {key}). "
            "Monthly free budget is exhausted! Use `--fast` (0 CI min), switch `provider` to "
            "`codemagic` (500 real 1x macOS min/mo) or `self-hosted` in wintoios.json."
        )
    elif percent >= 90.0:
        level = "warn_90"
        advice = (
            f"CI quota critical ({percent:.0f}%: {used_billed}/{limit_minutes} billed min used in {key}). "
            "Consider `--fast` for Dart-only edits or switching `provider` to `codemagic` / `self-hosted`."
        )
    elif percent >= 75.0:
        level = "warn_75"
        advice = (
            f"CI quota alert ({percent:.0f}%: {used_billed}/{limit_minutes} billed min used in {key}). "
            f"{BUDGET_CAP_GUIDANCE}"
        )
    else:
        level = "ok"
        advice = (
            f"CI budget check ({provider}, {multiplier}x): "
            f"{used_billed}/{limit_minutes} billed min used in {key} ({percent:.0f}%)."
        )

    return QuotaReport(
        provider=provider,
        month_key=key,
        used_billed_minutes=used_billed,
        limit_minutes=limit_minutes,
        multiplier=multiplier,
        source=source,
        percent_used=percent,
        warning_level=level,
        message=advice,
    )
