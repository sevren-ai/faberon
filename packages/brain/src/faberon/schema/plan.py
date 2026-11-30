"""Research plan: the typed rulebook a campaign is governed by (external model)"""

import re
import shlex
from pathlib import Path

from pydantic import BaseModel, Field, field_validator

from .constants import MIN_PROSE_LENGTH

# A bare metric name the parser can match literally against the job log.
_METRIC_NAME_RE = re.compile(r"[A-Za-z0-9_.:/-]+")


class Command(BaseModel):
    """What one experiment job runs: a program and its arguments."""

    program: str = Field(min_length=1)
    args: list[str] = Field(default_factory=list)

    @field_validator("program")
    @classmethod
    def _program_is_a_bare_name(cls, value: str) -> str:
        """A path would name an executable directly, bypassing the allowlist."""
        if "/" in value:
            raise ValueError("program must be a bare name, not a path")
        return value

    @property
    def argv(self) -> list[str]:
        """The command as an argument vector."""
        return [self.program, *self.args]


class ResearchPlan(BaseModel):
    """Typed research plan accepted by the Faberon brain."""

    goal: str = Field(min_length=MIN_PROSE_LENGTH)
    command: Command
    target_file: str = Field(min_length=1)
    metric: str = Field(min_length=1)
    baseline: float
    budget_gpu_hours: float = Field(gt=0)
    max_experiments: int = Field(ge=1)
    max_concurrency: int = Field(default=1, ge=1)
    gpus: int = Field(default=1, ge=1)
    walltime: int = Field(gt=0)  # in minutes

    @field_validator("command", mode="before")
    @classmethod
    def _command_from_string(cls, value: object) -> object:
        """A bare string is split shell-style into program and args."""
        if isinstance(value, str):
            try:
                parts = shlex.split(value)
            except ValueError as e:
                raise ValueError(f"command is not splittable: {e}") from e
            if not parts:
                raise ValueError("command must not be empty")
            return {"program": parts[0], "args": parts[1:]}
        return value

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


# Programs that execute a script file, with the flags that supply code
# inline instead.
_INLINE_FLAGS = {
    "python": {"-c"},
    "python3": {"-c"},
    "uv": {"-c"},
    "bash": {"-c"},
    "sh": {"-c"},
    "node": {"-e", "--eval"},
    "Rscript": {"-e"},
    "julia": {"-e", "-E", "--eval"},
    "ruby": {"-e"},
    "perl": {"-e", "-E"},
}
_SCRIPT_RUNNERS = frozenset(_INLINE_FLAGS)


def check_command_script(repo_path: str, command: Command) -> None:
    """Script runners must execute a script that exists inside the repo.

    The script is the first argument that is an existing file in the repo.
    An inline-code flag (``-c``, ``-e``) before it means the code never
    touches the repo: rejected. Programs not known as script runners pass
    unchecked.
    """
    if command.program not in _SCRIPT_RUNNERS:
        return
    repo = Path(repo_path).resolve()
    inline = _INLINE_FLAGS[command.program]
    for arg in command.args:
        resolved = (repo / arg).resolve()
        if resolved.is_relative_to(repo) and resolved.is_file():
            return
        if arg in inline:
            break
    raise ValueError(
        f"{command.program} must run a script that exists in the repo; "
        "inline code (for example -c) is not allowed"
    )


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
