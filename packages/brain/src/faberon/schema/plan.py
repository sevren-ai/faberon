"""Research plan: the typed rulebook a campaign is governed by (external model)"""

import re
import shlex
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .constants import MIN_PROSE_LENGTH

# A bare metric name the parser can match literally against the job log.
_METRIC_NAME_RE = re.compile(r"[A-Za-z0-9_.:/-]+")


def _require_bare_name(value: str) -> str:
    """A path would name an executable directly, bypassing the allowlist."""
    if "/" in value:
        raise ValueError("program must be a bare name, not a path")
    return value


def _looks_like_flag(token: str) -> bool:
    return token.startswith("-") and token != "-"


class Command(BaseModel):
    """What one experiment job runs: a program and its arguments."""

    program: str = Field(min_length=1)
    args: list[str] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _from_string(cls, value: object) -> object:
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

    @field_validator("program")
    @classmethod
    def _program_is_a_bare_name(cls, value: str) -> str:
        """A path would name an executable directly, bypassing the allowlist."""
        return _require_bare_name(value)

    @property
    def argv(self) -> list[str]:
        """The command as an argument vector."""
        return [self.program, *self.args]


def validate_edit_path(value: str) -> str:
    """Validate one repository-relative path allowed in an edit policy."""
    path = Path(value)
    if not value or value.endswith("/") or not path.name:
        raise ValueError(f"edit policy path {value!r} must name a file")
    if path.is_absolute():
        raise ValueError(f"edit policy path {value!r} must be relative")
    if any(part in ("", ".", "..") for part in value.split("/")):
        raise ValueError(f"edit policy path {value!r} must not contain traversal")
    if any(char in value for char in "*?["):
        raise ValueError(f"edit policy path {value!r} must not contain globs")
    if any(char in value for char in "\0\n\r"):
        raise ValueError(f"edit policy path {value!r} contains invalid characters")
    if ".git" in path.parts or ".faberon" in path.parts or path.name == ".gitignore":
        raise ValueError(f"edit policy path {value!r} is protected")
    return value


class EditPolicy(BaseModel):
    """Which repository files a proposal may replace or create."""

    mode: Literal["only", "all_except"]
    paths: list[str]
    allow_new_files: bool = False

    @field_validator("paths")
    @classmethod
    def _paths_are_exact_files(cls, values: list[str]) -> list[str]:
        if len(values) != len(set(values)):
            raise ValueError("edit policy paths must not contain duplicates")
        for value in values:
            validate_edit_path(value)
        return values

    @model_validator(mode="after")
    def _only_is_closed_allowlist(self) -> EditPolicy:
        if self.mode == "only" and not self.paths:
            raise ValueError("only edit policy requires at least one path")
        if self.mode == "only" and self.allow_new_files:
            raise ValueError("only edit policy does not allow new files")
        return self

    def allows(self, path: str, *, new_file: bool) -> bool:
        """Return whether this policy permits an existing or new file edit."""
        if self.mode == "only":
            return path in self.paths
        # all-except mode
        if path in self.paths:
            return False
        if not new_file:
            return True
        # a new file
        return self.allow_new_files


class ResearchPlan(BaseModel):
    """Typed research plan accepted by the Faberon brain."""

    goal: str = Field(min_length=MIN_PROSE_LENGTH)
    command: Command
    edit_policy: EditPolicy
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


class ProgramPolicy(BaseModel):
    """What a plan's command may do with one program.
    Anything not listed is rejected at campaign creation.

    ``subcommands`` restrict the first argument (e.g. only ``run`` for ``uv``)
    ``flags`` are boolean switches matched as exact tokens
    ``value_flags`` additionally consume the next token, which must not look
    like a flag itself, nor contain ``=`` for scriptless programs
    With ``needs_script`` the first positional must resolve to a file inside
    the repo; later tokens belong to the script and are unchecked
    Without ``needs_script`` (make, cargo) flags are valid anywhere in argv,
    so every token is checked and bare tokens pass as positionals;
    positionals containing ``=`` (variable assignments) are rejected
    With ``inner_command`` (``uv run``) the remaining args are recursively
    validated; the script-or-path rule below is calibrated to uv's
    resolution and is the only shipped user
    ``--`` ends checking only with ``allow_ddash`` (default true); make sets
    it false because variable assignments after ``--`` are still parsed
    """

    model_config = ConfigDict(extra="forbid")

    program: str = Field(min_length=1)
    subcommands: list[str] = Field(default_factory=list)
    flags: list[str] = Field(default_factory=list)
    value_flags: list[str] = Field(default_factory=list)
    needs_script: bool = True
    inner_command: bool = False
    allow_ddash: bool = True

    @field_validator("program")
    @classmethod
    def _program_is_a_bare_name(cls, value: str) -> str:
        """A policy only matches a plan's program, which is a bare name."""
        return _require_bare_name(value)


def _resolves_into_dot_git(repo: Path, resolved: Path) -> bool:
    """True when the resolved path is the repo's .git or anything under it."""
    relative = resolved.relative_to(repo)
    return bool(relative.parts) and relative.parts[0] == ".git"


def _require_repo_script(repo: Path, program: str, script: str) -> None:
    resolved = (repo / script).resolve()
    if not resolved.is_relative_to(repo) or not resolved.is_file():
        raise ValueError(
            f"{program} must run a script that exists in the repo; "
            "inline code is not allowed"
        )
    if _resolves_into_dot_git(repo, resolved):
        raise ValueError(f"{program} must not run a script inside .git")


def check_command(
    repo_path: str, command: Command, policies: list[ProgramPolicy]
) -> list[str]:
    """A command must satisfy the operator's allowlist entry for its program.

    Unknown programs, unknown subcommands, unknown flags, and scripts outside
    the repo are all rejected: anything not explicitly allowed is denied.
    Returns the repo-relative script paths the command runs.
    """
    policy = next((p for p in policies if p.program == command.program), None)
    if policy is None:
        raise ValueError(
            f"program {command.program!r} is not on the command allowlist: "
            "add a command_allowlist entry for it in the config file"
        )
    args = list(command.args)
    if policy.subcommands:
        if not args or args[0] not in policy.subcommands:
            allowed = ", ".join(policy.subcommands)
            raise ValueError(
                f"{command.program} allows only these subcommands: {allowed}"
            )
        args = args[1:]
    # Interpreters stop flag parsing at the script and inner commands are
    # re-validated from the first positional; other programs (make, cargo)
    # parse flags anywhere in argv, so every token must be checked.
    scan_all = not policy.needs_script and not policy.inner_command
    index = 0
    while index < len(args):
        token = args[index]
        if token == "--":
            if not policy.allow_ddash:
                raise ValueError(f"`--` is not allowed for {command.program!r}")
            index += 1
            break
        if _looks_like_flag(token):
            name, sep, _ = token.partition("=")
            if not sep and name in policy.flags:
                index += 1
                continue
            if name in policy.value_flags:
                if sep:
                    index += 1
                    continue
                if index + 1 < len(args) and not _looks_like_flag(args[index + 1]):
                    value = args[index + 1]
                    if scan_all and "=" in value:
                        # make consumes only numeric values after -j; anything
                        # else falls through and is parsed as an assignment.
                        raise ValueError(
                            f"value {value!r} for {token!r} is not allowed for "
                            f"{command.program!r}: it may be parsed as a "
                            "variable assignment"
                        )
                    index += 2  # the value is data, passed through unchecked
                    continue
                raise ValueError(f"flag {token!r} for {command.program} needs a value")
            raise ValueError(
                f"flag {token!r} is not allowed for {command.program!r}: allow "
                "it in the program's command_allowlist entry (inline code "
                "flags like -c are rejected by default)"
            )
        if scan_all:
            if "=" in token:
                # make expands VAR=... positionals as makefile code at parse
                # time; targets never contain '=' in practice.
                raise ValueError(
                    f"positional {token!r} is not allowed for "
                    f"{command.program!r}: variable assignments can be "
                    "expanded as code by the program"
                )
            index += 1  # a positional: make target, cargo test filter
            continue
        break
    rest = args[index:]
    if policy.inner_command:
        if not rest:
            raise ValueError(f"{command.program} needs a command to run")
        if any(p.program == rest[0] for p in policies):
            inner = Command(program=rest[0], args=rest[1:])
            return check_command(repo_path, inner, policies)
        # Not a known program: it must be a script in the repo,
        # for example `uv run train.py`. A bare name without a path
        # separator or .py suffix would be looked up on PATH, not in the repo.
        if "/" not in rest[0] and not rest[0].endswith(".py"):
            raise ValueError(
                f"{command.program} would look up {rest[0]!r} on PATH, not "
                "in the repo; use a .py script or an explicit path like "
                f"./{rest[0]}"
            )
        repo = Path(repo_path).resolve()
        _require_repo_script(repo, command.program, rest[0])
        return [rest[0]]
    if policy.needs_script:
        if not rest:
            raise ValueError(
                f"{command.program} must run a script that exists in the repo"
            )
        repo = Path(repo_path).resolve()
        _require_repo_script(repo, command.program, rest[0])
        return [rest[0]]
    # No script: every argument was checked as a flag or positional.
    return []


def resolve_target_in_repo(repo_path: str, target_file: str) -> Path:
    """Resolve the target file inside the repo, rejecting escape.

    The target must be a relative path whose resolved location stays under
    the resolved repo root. Rejects absolute paths, ``..`` traversal, and
    anything inside ``.git``.
    """
    target = Path(target_file)
    if target.is_absolute():
        raise ValueError("target_file must be a relative path")
    repo = Path(repo_path).resolve()
    current = repo
    for part in target.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError("target_file must not contain symlinks")
    resolved = (repo / target).resolve()
    if not resolved.is_relative_to(repo):
        raise ValueError("target_file must stay inside the repo")
    if _resolves_into_dot_git(repo, resolved):
        raise ValueError("target_file must not be inside .git")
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
        if "," in str(path) or ":" in str(path):
            raise ValueError(
                f"readonly_mounts entry {mount!r} contains ',' or ':', "
                "which the container mount syntax cannot represent"
            )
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
