"""Read, validate, and write complete file replacements for experiments."""

import ast
from pathlib import Path

from ..schema.plan import (
    EditPolicy,
    read_target_text,
    resolve_target_in_repo,
    validate_edit_path,
)
from .tree import get_tracked_files, is_tracked_file


def read_tracked_file(repo: Path, path: str) -> str:
    """Read one tracked, non-symlinked UTF-8 file from the repository."""
    resolve_target_in_repo(str(repo), path)
    if not is_tracked_file(repo, path):
        raise ValueError(f"file {path!r} is not tracked in the repo")
    return read_target_text(str(repo), path)


def validate_replacements(
    repo: Path, policy: EditPolicy, files: dict[str, str]
) -> None:
    """Validate every replacement against the repository and edit policy."""
    tracked_names = {Path(path).name for path in get_tracked_files(repo)}
    for path, content in files.items():
        validate_edit_path(path)
        resolved = resolve_target_in_repo(str(repo), path)
        tracked = is_tracked_file(repo, path)
        if not policy.allows(path, new_file=not tracked):
            raise ValueError(f"file {path!r} is not allowed by the edit policy")
        if tracked:
            if content == read_tracked_file(repo, path):
                raise ValueError(
                    f"proposed file {path!r} is identical to the current file"
                )
        else:
            if resolved.exists():
                raise ValueError(
                    f"new file {path!r} already exists in the working tree"
                )
            if resolved.name in tracked_names:
                raise ValueError(
                    f"new file {path!r} would shadow a tracked file with the same name"
                )
        if path.lower().endswith(".py"):
            try:
                ast.parse(content)
            except SyntaxError as e:
                raise ValueError(
                    f"proposed file {path!r} is not valid Python: {e}"
                ) from e


def write_replacements(
    repo: Path, policy: EditPolicy, files: dict[str, str]
) -> None:
    """Validate and write all proposed replacements."""
    validate_replacements(repo, policy, files)
    for path, content in files.items():
        resolved = resolve_target_in_repo(str(repo), path)
        resolved.parent.mkdir(parents=True, exist_ok=True)
        resolved.write_text(content)
