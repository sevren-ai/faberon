"""Research plan: the typed rulebook a campaign is governed by (external model)"""

import re
from pathlib import Path

from pydantic import BaseModel, Field, field_validator

from .constants import MIN_PROSE_LENGTH

# A bare metric name the parser can match literally against the job log.
_METRIC_NAME_RE = re.compile(r"[A-Za-z0-9_.:/-]+")


class ResearchPlan(BaseModel):
    """Typed research plan accepted by the Faberon brain."""

    goal: str = Field(min_length=MIN_PROSE_LENGTH)
    command: str = Field(min_length=1)
    target_file: str = Field(min_length=1)
    metric: str = Field(min_length=1)
    baseline: float
    budget_gpu_hours: float = Field(gt=0)
    max_experiments: int = Field(ge=1)
    max_concurrency: int = Field(default=1, ge=1)
    gpus: int = Field(default=1, ge=1)
    walltime: int = Field(gt=0)  # in minutes
    readonly_mounts: list[str] = Field(default_factory=list)

    @field_validator("metric")
    @classmethod
    def _metric_is_a_bare_name(cls, value: str) -> str:
        """Comments like '(lower = better)' would never match the job log."""
        if not _METRIC_NAME_RE.fullmatch(value):
            raise ValueError(
                "metric must be a bare name, e.g. 'val_bpb', "
                "spaces or additional comments are not allowed"
            )
        return value


def resolve_target_in_repo(repo_path: str, target_file: str) -> Path:
    """Resolve the target file inside the repo, rejecting escape.

    The target must be a relative path whose resolved location stays under
    the resolved repo root. Rejects absolute paths and ``..`` traversal.
    """
    target = Path(target_file)
    if target.is_absolute():
        raise ValueError("target_file must be a relative path")
    repo = Path(repo_path).resolve()
    resolved = (repo / target).resolve()
    if not resolved.is_relative_to(repo):
        raise ValueError("target_file must stay inside the repo")
    return resolved


def resolve_readonly_mounts(root: str | None, mounts: list[str]) -> list[str]:
    """Validate and resolve a plan's read-only mounts, rejecting escape."""
    if not mounts:
        return []
    if root is None:
        raise ValueError(
            "plan has readonly_mounts, but no Faberon readonly_root is configured"
        )
    resolved_root = Path(root).resolve()
    resolved = []
    for mount in mounts:
        path = Path(mount)
        if not path.is_absolute():
            raise ValueError(f"readonly_mounts entry {mount!r} must be absolute")
        path = path.resolve()
        if not path.is_relative_to(resolved_root):
            raise ValueError(f"readonly_mounts entry {mount!r} escapes readonly_root")
        if not path.is_dir():
            raise ValueError(f"readonly_mounts entry {mount!r} is not a directory")
        resolved.append(str(path))
    return resolved


def read_target_text(repo_path: str, target_file: str) -> str:
    """Resolve the target inside the repo and read it as UTF-8 text.

    Raises ValueError naming the target
    when it is missing, unreadable, or not UTF-8 text.
    """
    resolved = resolve_target_in_repo(repo_path, target_file)
    try:
        return resolved.read_text()
    except UnicodeDecodeError as e:
        raise ValueError(f"target_file {target_file!r} is not a UTF-8 text file") from e
    except OSError as e:
        raise ValueError(f"target_file {target_file!r} is not readable: {e}") from e
