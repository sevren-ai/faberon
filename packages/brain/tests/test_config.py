"""Tests for the persistent config file (faberon.config)."""

import ast
import os
import stat
import subprocess
from pathlib import Path

import pytest

from faberon import config


@pytest.fixture
def config_file(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """Point FABERON_CONFIG at a path in tmp_path; return that path."""
    path = tmp_path / "config.toml"
    monkeypatch.setenv("FABERON_CONFIG", str(path))
    return path


def test_config_path_default(monkeypatch: pytest.MonkeyPatch):
    """Without FABERON_CONFIG, the config path is the platform default."""
    monkeypatch.delenv("FABERON_CONFIG", raising=False)
    assert config.config_path() == config._DEFAULT_CONFIG_PATH


def test_config_path_env_override(config_file):
    """FABERON_CONFIG overrides the config path."""
    assert config.config_path() == config_file


def test_load_missing_file(config_file):
    """A missing config file loads as empty."""
    assert config.load() == {}


def test_load_invalid_toml(config_file):
    """Unparseable TOML raises a ConfigError."""
    config_file.write_text("this is = = not toml\n")
    with pytest.raises(config.ConfigError, match="invalid config"):
        config.load()


def test_get_reads_the_file(config_file):
    """config._get returns the file's value, or None when absent."""
    assert config._get("api_token") is None

    config_file.write_text('api_token = "from-file"\n')
    assert config._get("api_token") == "from-file"


def test_get_ignores_env_vars(config_file, monkeypatch: pytest.MonkeyPatch):
    """The file is the only source: a FABERON_* env var does not override it."""
    config_file.write_text('api_token = "from-file"\n')
    monkeypatch.setenv("FABERON_API_TOKEN", "from-env")
    assert config._get("api_token") == "from-file"


def test_api_url(config_file):
    """api_url comes from the key, or derives from host and port."""
    with pytest.raises(config.ConfigError):
        config.api_url()  # no api_url, host, or port in the file
    config_file.write_text('host = "127.0.0.1"\nport = 9100\n')
    assert config.api_url() == "http://127.0.0.1:9100"
    config_file.write_text('api_url = "http://elsewhere:9000/"\nport = 9100\n')
    assert config.api_url() == "http://elsewhere:9000"


def test_get_keeps_toml_types(config_file):
    """Values keep their TOML types: ints stay ints, strings stay strings."""
    config_file.write_text('port = 9000\nhost = "0.0.0.0"\n')
    assert config.port() == 9000
    assert config.host() == "0.0.0.0"


def test_required_accessors_raise(config_file):
    """Mandatory settings raise a clear error when the file lacks them."""
    for accessor in (
        config.database_url,
        config.model,
        config.host,
        config.port,
        config.proposer_timeout,
        config.state_dir,
        config.command_allowlist,
        config.exp_root,
        config.job_cpus,
        config.job_memory,
    ):
        with pytest.raises(config.ConfigError, match="run `faberon init`"):
            accessor()


def test_optional_accessors_return_none(config_file):
    """Optional settings return None; absence is the value, not a default."""
    assert config.api_token() is None
    assert config.slurm_account() is None
    assert config.slurm_gpus() is None
    assert config.max_gpus() is None
    assert config.readonly_root() is None
    assert config.max_time() is None
    with pytest.raises(config.ConfigError, match="run `faberon init`"):
        config.max_gpus(raise_on_none=True)


def test_job_resources(config_file):
    """Job resources accept positive values, Slurm site control, and zero GPUs."""
    config.write(config_file, {"job_cpus": -1, "job_memory": 4, "max_gpus": 0}, {})
    assert config.job_cpus() == -1
    assert config.job_memory() == 4
    assert config.max_gpus(raise_on_none=True) == 0

    config.write(config_file, {"job_cpus": 2, "job_memory": -1, "max_gpus": 3}, {})
    assert config.job_cpus() == 2
    assert config.job_memory() == -1
    assert config.max_gpus() == 3


@pytest.mark.parametrize("key", ["job_cpus", "job_memory"])
@pytest.mark.parametrize("value", [0, -2, 1.5, "1", True])
def test_job_resources_reject_invalid(config_file, key, value):
    """CPU and memory reject zero, invalid sentinels, and non-integers."""
    config.write(config_file, {key: value}, {})
    with pytest.raises(config.ConfigError, match=key):
        getattr(config, key)()


@pytest.mark.parametrize("value", [-1, 1.5, "1", True])
def test_max_gpus_rejects_invalid(config_file, value):
    """The GPU cap rejects negative and non-integer values."""
    config.write(config_file, {"max_gpus": value}, {})
    with pytest.raises(config.ConfigError, match="max_gpus"):
        config.max_gpus()


def test_container_image(config_file):
    """The configured path wins; unset, the default location applies."""
    assert config.container_image() == config.DEFAULT_CONTAINER_IMAGE
    config_file.write_text('container_image = "/images/faberon.sqsh"\n')
    assert config.container_image() == "/images/faberon.sqsh"


def test_env_table(config_file):
    """The [env] table reads back as string values."""
    config_file.write_text('[env]\nKEY = "value"\n')
    assert config.env_table() == {"KEY": "value"}


def test_job_python(config_file):
    """The configured interpreter wins; unset, /usr/bin/python3 applies."""
    assert config.job_python() == "/usr/bin/python3"
    config_file.write_text('job_python = "/usr/local/bin/python3.13"\n')
    assert config.job_python() == "/usr/local/bin/python3.13"


def test_apply_env(config_file, monkeypatch: pytest.MonkeyPatch):
    """The [env] table fills in unset variables and leaves set ones alone."""
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "already-set")
    config_file.write_text(
        '[env]\nOPENROUTER_API_KEY = "sk-or"\nOPENAI_API_KEY = "from-file"\n'
    )
    config.apply_env()
    assert os.environ["OPENROUTER_API_KEY"] == "sk-or"
    assert os.environ["OPENAI_API_KEY"] == "already-set"


def test_write_roundtrip_and_permissions(config_file):
    """write persists settings and env vars with owner-only permissions."""
    config.write(
        config_file,
        {
            "api_token": "tok:en",
            "database_url": "postgres:///faberon",
            "model": "openrouter:x/y",
            "executor": "slurm",
            "slurm_gpus": 2,
        },
        {"OPENROUTER_API_KEY": "sk-or"},
    )
    mode = stat.S_IMODE(config_file.stat().st_mode)
    assert mode == 0o600
    loaded = config.load()
    assert loaded["api_token"] == "tok:en"
    assert loaded["slurm_gpus"] == 2
    assert loaded["env"] == {"OPENROUTER_API_KEY": "sk-or"}


def test_write_creates_private_parent(tmp_path):
    """write creates a missing parent directory as owner-only."""
    path = tmp_path / "newdir" / "config.toml"
    config.write(path, {"api_token": "tok"}, {})
    mode = stat.S_IMODE(path.parent.stat().st_mode)
    assert mode == 0o700


def _previous_default_allowlist() -> list[dict]:
    """The DEFAULT_COMMAND_ALLOWLIST literal from config.py at the base ref."""
    root = Path(config.__file__).parents[4]  # the repo root
    # In CI, compare against the PR's base branch; locally, against HEAD.
    base = os.environ.get("GITHUB_BASE_REF")
    ref = f"origin/{base}" if base else "HEAD"
    path = "packages/brain/src/faberon/config.py"
    result = subprocess.run(
        ["git", "-C", str(root), "show", f"{ref}:{path}"],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        pytest.skip(f"no git history for config.py at {ref}")
    for node in ast.parse(result.stdout).body:
        name = getattr(getattr(node, "target", None), "id", "")
        if (
            isinstance(node, ast.AnnAssign)
            and node.value is not None
            and name == "DEFAULT_COMMAND_ALLOWLIST"
        ):
            return ast.literal_eval(node.value)
    pytest.skip(f"no DEFAULT_COMMAND_ALLOWLIST at {ref}")


def test_command_allowlist_duplicate(config_file):
    """Duplicate program entries fail loudly instead of first-wins-silently."""
    config_file.write_text(
        '[[command_allowlist]]\nprogram = "python"\nflags = ["-I"]\n'
        '[[command_allowlist]]\nprogram = "python"\nflags = ["-O"]\n'
    )
    with pytest.raises(config.ConfigError, match="duplicate command_allowlist"):
        config.command_allowlist()


def test_allowlist_history_covers_previous_defaults():
    """Editing DEFAULT_COMMAND_ALLOWLIST requires recording the old stamp.

    Compares the working tree against the PR's base branch in CI (else HEAD):
    catches a forgotten COMMAND_ALLOWLIST_HISTORY entry.
    """
    previous = _previous_default_allowlist()
    if previous == config.DEFAULT_COMMAND_ALLOWLIST:
        return
    stamp = config.command_allowlist_hash(previous)
    assert stamp in config.COMMAND_ALLOWLIST_HISTORY, (
        "DEFAULT_COMMAND_ALLOWLIST changed but the previous defaults' stamp "
        "is missing from COMMAND_ALLOWLIST_HISTORY (see CONTRIBUTING.md)"
    )
