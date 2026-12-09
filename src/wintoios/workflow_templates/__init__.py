"""GitHub Actions and Codemagic workflow template rendering and installation."""

from __future__ import annotations

from importlib import resources
from pathlib import Path

WORKFLOW_FILENAME = "wintoios-build.yml"
CODEMAGIC_FILENAME = "codemagic.yaml"


def load_workflow_template() -> str:
    """Load the packaged `wintoios-build.yml` workflow template."""
    template_file = resources.files("wintoios.workflow_templates").joinpath(
        "templates", WORKFLOW_FILENAME
    )
    return template_file.read_text(encoding="utf-8")


def load_codemagic_template() -> str:
    """Load the packaged `codemagic.yaml` template (500 free 1x macOS min/mo)."""
    template_file = resources.files("wintoios.workflow_templates").joinpath(
        "templates", CODEMAGIC_FILENAME
    )
    return template_file.read_text(encoding="utf-8")


def write_workflow_file(project_root: Path, overwrite: bool = True) -> Path:
    """Write `.github/workflows/wintoios-build.yml` into a Flutter project."""
    workflows_dir = project_root / ".github" / "workflows"
    workflows_dir.mkdir(parents=True, exist_ok=True)
    target = workflows_dir / WORKFLOW_FILENAME
    if target.exists() and not overwrite:
        return target
    target.write_text(load_workflow_template(), encoding="utf-8", newline="\n")
    return target


def write_codemagic_file(project_root: Path, overwrite: bool = True) -> Path:
    """Write `codemagic.yaml` into a Flutter project when `provider == 'codemagic'`."""
    target = project_root / CODEMAGIC_FILENAME
    if target.exists() and not overwrite:
        return target
    target.write_text(load_codemagic_template(), encoding="utf-8", newline="\n")
    return target
