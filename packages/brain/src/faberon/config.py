"""Operator configuration, shared by the CLI, the chat interface, and the server.

The TOML config file is written by ``faberon init`` and it's the only configuration
mechanism.
An ``[env]`` table in the file carries provider credentials. The server exports
these into its process at startup without overwriting variables that are already set.
"""

import hashlib
import json
import os
import secrets
import tempfile
import tomllib
from pathlib import Path
from typing import Any, Literal, overload

from .schema.plan import ProgramPolicy

_DEFAULT_CONFIG_PATH = Path("~/.config/faberon/config.toml").expanduser()

# Built-in defaults for `faberon init`
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8000
DEFAULT_DB_URL = "postgres:///faberon"
DEFAULT_PROPOSER_TIMEOUT = 600.0
DEFAULT_STATE_DIR = os.path.join(os.path.expanduser("~"), ".local", "share", "faberon")
DEFAULT_EXP_ROOT = os.path.expanduser("~")
DEFAULT_CONTAINER_IMAGE = os.path.join(DEFAULT_STATE_DIR, "faberon.sqsh")
DEFAULT_JOB_PYTHON = "/usr/bin/python3"
# One entry per program a plan's command may use; the fields mirror
# schema.plan.ProgramPolicy. Anything not listed here is rejected.
DEFAULT_COMMAND_ALLOWLIST: list[dict[str, Any]] = [
    {
        "program": "python",
        "flags": ["-I", "-O", "-OO", "-B", "-u", "-s", "-S", "-E", "-q"],
        "value_flags": ["-X", "-W"],
    },
    {
        "program": "python3",
        "flags": ["-I", "-O", "-OO", "-B", "-u", "-s", "-S", "-E", "-q"],
        "value_flags": ["-X", "-W"],
    },
    {
        "program": "uv",
        "subcommands": ["run"],
        "flags": [
            "--no-sync",
            "--locked",
            "--frozen",
            "--isolated",
            "--no-project",
            "--active",
        ],
        "inner_command": True,
    },
    {"program": "bash", "flags": ["-x", "-e", "-u"], "value_flags": ["-o"]},
    {"program": "sh", "flags": ["-x", "-e", "-u"], "value_flags": ["-o"]},
    {
        "program": "make",
        "flags": ["-s", "-k", "-B", "-n"],
        "value_flags": ["-j"],
        "needs_script": False,
        "allow_ddash": False,
    },
    {
        "program": "cargo",
        "subcommands": ["build", "run", "test"],
        "flags": [
            "--release",
            "-r",
            "--offline",
            "--locked",
            "--frozen",
            "--keep-going",
            "--all-features",
            "--no-default-features",
            "--verbose",
            "-v",
            "--quiet",
            "-q",
        ],
        "value_flags": [
            "--bin",
            "--package",
            "-p",
            "--features",
            "-F",
            "--profile",
            "--jobs",
            "-j",
        ],
        "needs_script": False,
    },
    {
        "program": "node",
        "flags": ["--no-warnings"],
        "value_flags": ["--max-old-space-size"],
    },
    {
        "program": "Rscript",
        "flags": [
            "--vanilla",
            "--no-save",
            "--no-restore",
            "--no-environ",
            "--quiet",
            "--slave",
        ],
    },
    {
        "program": "julia",
        "flags": ["-q", "--quiet", "-O0", "-O1", "-O2", "-O3"],
        "value_flags": ["-t", "--threads", "-p", "--procs"],
    },
    {"program": "ruby", "flags": ["-w", "-W0", "-W1", "-W2", "-d"]},
    {"program": "perl", "flags": ["-w", "-T"]},
]


def command_allowlist_hash(table: list[dict[str, Any]]) -> str:
    """The canonical hash of an allowlist table: the drift stamp's scheme."""
    return hashlib.sha256(json.dumps(table, sort_keys=True).encode()).hexdigest()[:12]


# Hash of the shipped defaults. The config's command_allowlist_stamp records
# which defaults the table was written from or last reviewed against, so
# later drift is detectable. Any edit to the list changes it.
COMMAND_ALLOWLIST_STAMP: str = command_allowlist_hash(DEFAULT_COMMAND_ALLOWLIST)

# Stamps of past shipped default sets. When DEFAULT_COMMAND_ALLOWLIST
# changes, append its stamp from before the edit so init can recognize a
# pristine table written by an older Faberon and offer to replace it.
COMMAND_ALLOWLIST_HISTORY: list[str] = ["87055fc1928c"]


class ConfigError(RuntimeError):
    """The config file exists but cannot be parsed."""


def config_path() -> Path:
    """The config file path: ``$FABERON_CONFIG`` or the default location."""
    config_path = os.environ.get("FABERON_CONFIG") or _DEFAULT_CONFIG_PATH
    return Path(config_path).expanduser()


def load() -> dict[str, Any]:
    """The parsed config file. Empty dict when the file does not exist."""
    path = config_path()
    if not path.exists():
        return {}
    try:
        with path.open("rb") as handle:
            return tomllib.load(handle)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"invalid config at {path}: {exc}") from exc


def _get(key: str, raise_on_none: bool = False) -> Any:
    """One raw value from the config file, or None when the key is absent.
    If raise_on_none is set to True and the value is None/empty, raise a ConfigError."""
    value = load().get(key)
    if not value and raise_on_none:
        raise ConfigError(f"no {key} in the config file: run `faberon init`")
    return value


def database_url() -> str:
    """The Postgres connection URL."""
    return _get("database_url", raise_on_none=True)


def model() -> str:
    """The proposer's LLM, for example ``openrouter:provider/model``."""
    return _get("model", raise_on_none=True)


def host() -> str:
    """The address ``faberon serve`` binds to."""
    return _get("host", raise_on_none=True)


def port() -> int:
    """The port ``faberon serve`` binds to."""
    return int(_get("port", raise_on_none=True))


def proposer_timeout() -> float:
    """Timeout (seconds) for one proposer LLM call."""
    return float(_get("proposer_timeout", raise_on_none=True))


def state_dir() -> str:
    """The local executor's private state directory."""
    return _get("state_dir", raise_on_none=True)


def exp_root() -> str:
    """The directory campaign repos must live under."""
    return _get("experiment_root", raise_on_none=True)


def command_allowlist() -> list[ProgramPolicy]:
    """The per-program policy a plan's command must satisfy."""
    raw = _get("command_allowlist", raise_on_none=True)
    policies = [ProgramPolicy.model_validate(entry) for entry in raw]
    seen: set[str] = set()
    for policy in policies:
        if policy.program in seen:
            raise ConfigError(
                f"duplicate command_allowlist entries for {policy.program!r}: "
                "merge them into one table per program"
            )
        seen.add(policy.program)
    return policies


@overload
def api_token(raise_on_none: Literal[True]) -> str: ...


@overload
def api_token(raise_on_none: bool = False) -> str | None: ...


def api_token(raise_on_none: bool = False) -> str | None:
    """The bearer token guarding the API; None leaves a local server unguarded."""
    return _get("api_token", raise_on_none=raise_on_none)


@overload
def slurm_account(raise_on_none: Literal[True]) -> str: ...


@overload
def slurm_account(raise_on_none: bool = False) -> str | None: ...


def slurm_account(raise_on_none: bool = False) -> str | None:
    """The Slurm account to bill jobs to, or None for the local executor."""
    return _get("slurm_account", raise_on_none=raise_on_none)


@overload
def slurm_gpus(raise_on_none: Literal[True]) -> int: ...


@overload
def slurm_gpus(raise_on_none: bool = False) -> int | None: ...


def slurm_gpus(raise_on_none: bool = False) -> int | None:
    """Max GPUs per Slurm job (deployment-side cap), or None for the local executor."""
    value = _get("slurm_gpus", raise_on_none=raise_on_none)
    return int(value) if value is not None else None


def _integer_setting(key: str, value: Any) -> int:
    """Require a TOML integer, rejecting bools and lossy numeric conversions."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{key} must be an integer, got {value!r}")
    return value


def _job_resource(key: str) -> int:
    """Read a positive job resource, or -1 for Slurm site control."""
    value = _integer_setting(key, _get(key, raise_on_none=True))
    if value != -1 and value <= 0:
        raise ConfigError(f"{key} must be -1 or a positive integer, got {value}")
    return value


def job_cpus() -> int:
    """CPUs per job, or -1 to leave CPU selection to the Slurm site."""
    return _job_resource("job_cpus")


def job_memory() -> int:
    """Memory per job in GiB, or -1 to leave selection to the Slurm site."""
    return _job_resource("job_memory")


@overload
def max_gpus(raise_on_none: Literal[True]) -> int: ...


@overload
def max_gpus(raise_on_none: bool = False) -> int | None: ...


def max_gpus(raise_on_none: bool = False) -> int | None:
    """Max GPUs per job for either executor, or None when not configured."""
    value = load().get("max_gpus")
    if value is None:
        if raise_on_none:
            raise ConfigError("no max_gpus in the config file: run `faberon init`")
        return None
    value = _integer_setting("max_gpus", value)
    if value < 0:
        raise ConfigError(f"max_gpus must be non-negative, got {value}")
    return value


def container_image() -> str:
    """The image file Slurm jobs run in: the configured path, or the default."""
    return _get("container_image") or DEFAULT_CONTAINER_IMAGE


def job_python() -> str:
    """The interpreter the dependency sync pins, or the default /usr/bin/python3."""
    return _get("job_python") or DEFAULT_JOB_PYTHON


def readonly_root() -> str | None:
    """Allowlist root for a plan's ``readonly_mounts``, or None to forbid them."""
    return _get("readonly_root")


def max_time() -> int | None:
    """The walltime cap in minutes, or None for no cap."""
    value = _get("max_time")
    return int(value) if value is not None else None


def api_url() -> str:
    """Where clients reach the server: ``api_url``, or derived from host/port."""
    url = _get("api_url")
    if url:
        return str(url).rstrip("/")
    return f"http://{host()}:{port()}"


def env_table() -> dict[str, str]:
    """The credentials in the config file's ``[env]`` table."""
    return {key: str(value) for key, value in load().get("env", {}).items()}


def apply_env() -> None:
    """Export the config file's ``[env]`` table, keeping variables already set."""
    for key, value in load().get("env", {}).items():
        os.environ.setdefault(key, str(value))


def generate_token() -> str:
    """A fresh API token."""
    return secrets.token_urlsafe(32)


def _toml_value(value: Any) -> str:
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        return json.dumps(value)
    return str(value)


def write(path: Path, values: dict[str, Any], env: dict[str, str]) -> None:
    """Write the config file atomically, private to the user (mode 0600)."""
    lines = ["# Written by `faberon init`"]
    # List-of-dict values become TOML array-of-tables, which must come
    # after the bare key/value lines to stay valid TOML.
    tables: list[tuple[str, list[dict[str, Any]]]] = []
    for key, value in values.items():
        if (
            isinstance(value, list)
            and value
            and all(isinstance(v, dict) for v in value)
        ):
            tables.append((key, value))
        else:
            lines.append(f"{key} = {_toml_value(value)}")
    for key, entries in tables:
        for entry in entries:
            lines.append("")
            lines.append(f"[[{key}]]")
            lines += [f"{k} = {_toml_value(v)}" for k, v in entry.items()]
    if env:
        lines += ["", "[env]"] + [
            f"{key} = {json.dumps(value)}" for key, value in env.items()
        ]
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".config-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write("\n".join(lines) + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise
