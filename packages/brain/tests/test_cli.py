"""Tests for the Faberon CLI."""

import json
import tomllib
import uuid

import httpx2
import psycopg
import pytest
import uvicorn
from typer.testing import CliRunner

import faberon
from faberon import cli
from faberon.api.app import GRACEFUL_SHUTDOWN_TIMEOUT, create_app_local
from faberon.executor import slurm as slurm_mod
from faberon.ledger import NewerSchemaError, SchemaError
from faberon.schema import EventType

runner = CliRunner()

CAMPAIGN_ID = str(uuid.uuid4())

_PLAN = {
    "goal": "Beat val_bpb baseline.",
    "command": {"program": "python3", "args": ["train.py"]},
    "target_file": "train.py",
    "metric": "val_bpb",
    "baseline": 1.42,
    "budget_gpu_hours": 100.0,
    "max_experiments": 3,
    "max_concurrency": 1,
    "walltime": 10,
}

_PROGRESS = {
    "experiments_done": 2,
    "gpu_hours_burned": 0.05,
    "baseline": 1.42,
    "best_metric": 1.1,
}

_CAMPAIGN_INFO = {
    "campaign": {
        "campaign_id": CAMPAIGN_ID,
        "workflow_id": CAMPAIGN_ID,
        "plan": _PLAN,
        "repo_path": "/tmp/my_repo",
        "poll_interval_seconds": 0.05,
        "created_at": "2026-10-01T03:42:22Z",
    },
    "status": "active",
    "progress": _PROGRESS,
    "stop_reason": None,
}

_EVENT = {
    "seq": 1,
    "ts": "2026-10-01T03:42:22Z",
    "campaign_id": CAMPAIGN_ID,
    "actor": "agent",
    "type": EventType.CAMPAIGN_CREATED.value,
    "reason": "plan accepted",
    "payload": {},
}


def _client_from_handler(handler) -> httpx2.Client:
    return httpx2.Client(
        base_url="http://testserver",
        transport=httpx2.MockTransport(handler),
        timeout=None,
    )


@pytest.fixture
def api_client(monkeypatch: pytest.MonkeyPatch):
    """Route the CLI's HTTP client through a mock transport."""
    responses: dict[tuple[str, str], object] = {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json=responses[(request.method, request.url.path)])

    monkeypatch.setattr(cli, "_make_client", lambda: _client_from_handler(handler))
    return responses


def test_bare_command_shows_help():
    """Bare `faberon` prints help"""
    result = runner.invoke(cli.app, [])
    assert "Usage" in result.output
    assert "serve" in result.output
    assert "list" in result.output


def test_version_flag():
    """`faberon --version` prints the package version and exits."""
    result = runner.invoke(cli.app, ["--version"])
    assert result.exit_code == 0
    assert result.output.strip() == f"faberon {faberon.__version__}"


def test_client_requires_socket_path(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """Without a socket path in the config file, the CLI exits with guidance."""
    monkeypatch.setenv("FABERON_CONFIG", str(tmp_path / "config.toml"))
    result = runner.invoke(cli.app, ["list"])
    assert result.exit_code == 2
    assert "faberon init" in result.output


def test_client_reads_socket_path_from_config(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    """The CLI takes its Unix socket path from the config file."""
    socket_path = tmp_path / "faberon.sock"
    config_file = tmp_path / "config.toml"
    config_file.write_text(f'socket_path = "{socket_path}"\n')
    monkeypatch.setenv("FABERON_CONFIG", str(config_file))
    captured = {}
    real_transport = cli.httpx2.HTTPTransport

    def capture_transport(uds):
        captured["uds"] = uds
        return real_transport(uds=uds)

    monkeypatch.setattr(cli.httpx2, "HTTPTransport", capture_transport)
    result = runner.invoke(cli.app, ["list"])
    assert result.exit_code == 1
    assert captured["uds"] == str(socket_path)
    assert "Cannot reach" in result.output


def test_api_error_is_friendly(monkeypatch: pytest.MonkeyPatch):
    """A 404 from the API prints the server's detail, not a traceback."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(404, json={"detail": "campaign not found"})

    monkeypatch.setattr(cli, "_make_client", lambda: _client_from_handler(handler))
    result = runner.invoke(cli.app, ["show", CAMPAIGN_ID])
    assert result.exit_code == 1
    assert "campaign not found" in result.output
    assert "Traceback" not in result.output


def test_connection_error_is_friendly(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """A down server prints a clear message, not a traceback."""
    socket_path = tmp_path / "faberon.sock"
    config_file = tmp_path / "config.toml"
    config_file.write_text(f'socket_path = "{socket_path}"\n')
    monkeypatch.setenv("FABERON_CONFIG", str(config_file))
    result = runner.invoke(cli.app, ["list"])
    assert result.exit_code == 1
    assert str(socket_path) in result.output
    assert "Cannot reach" in result.output
    assert "Traceback" not in result.output


_SERVE_CONFIG = (
    'database_url = "postgres:///faberon_test"\n'
    'model = "test-model"\n'
    "proposer_timeout = 600\n"
    'experiment_root = "/tmp"\n'
)

# Table syntax must come last: keys after it would land inside the table.
_SERVE_ALLOWLIST = '[[command_allowlist]]\nprogram = "python"\n'


def _stamped_allowlist() -> str:
    """The serve allowlist block stamped with the current defaults' hash."""
    return (
        f'command_allowlist_stamp = "{cli.config.COMMAND_ALLOWLIST_STAMP}"\n'
        + _SERVE_ALLOWLIST
    )


# Executor-agnostic serve behavior runs against both executors.
_SERVE_LOCAL = 'executor = "local"\n'
_SERVE_SLURM = 'executor = "slurm"\nslurm_account = "acct"\nslurm_gpus = 2\n'


def _serve_setup(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    extra_config: str = "",
    *,
    with_image: bool = True,
    stamped=True,
) -> dict:
    """Write a servable config file and capture the uvicorn invocation."""
    config_file = tmp_path / "config.toml"
    allowlist = _stamped_allowlist() if stamped else _SERVE_ALLOWLIST
    state_dir = tmp_path / "state"
    text = (
        _SERVE_CONFIG
        + f'state_dir = "{state_dir}"\n'
        + f'socket_path = "{state_dir / "faberon.sock"}"\n'
        + extra_config
    )
    if with_image:
        # The Slurm executor requires a container image; the local one ignores it.
        image = tmp_path / "image.sqsh"
        image.touch()
        text += f'container_image = "{image}"\n'
    config_file.write_text(text + allowlist)
    monkeypatch.setenv("FABERON_CONFIG", str(config_file))
    # Serve preflights the DB; stub the probes, there is no live Postgres here.
    monkeypatch.setattr(cli, "_probe_db", lambda url: None)
    monkeypatch.setattr(cli, "_ensure_schema", lambda url, migrate=False: None)
    # The pyxis probe depends on the machine's Slurm; tests patch it per case.
    monkeypatch.setattr(slurm_mod, "pyxis_available", lambda: True)
    captured = {}
    monkeypatch.setattr(
        uvicorn, "run", lambda *a, **kw: captured.update({"args": a, "kwargs": kw})
    )
    return captured


@pytest.mark.parametrize(
    "extra_config",
    [_SERVE_LOCAL, _SERVE_SLURM],
)
def test_serve_graceful_shutdown(
    tmp_path, monkeypatch: pytest.MonkeyPatch, extra_config: str
):
    """Production uvicorn gets a finite graceful-shutdown timeout."""
    captured = _serve_setup(tmp_path, monkeypatch, extra_config)
    result = runner.invoke(cli.app, ["serve"])
    assert result.exit_code == 0
    assert captured["kwargs"]["timeout_graceful_shutdown"] == GRACEFUL_SHUTDOWN_TIMEOUT


def test_serve_allowlist_drift(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """serve refuses an allowlist whose stamp does not match the defaults."""
    _serve_setup(tmp_path, monkeypatch, _SERVE_LOCAL, stamped=False)
    result = runner.invoke(cli.app, ["serve"])
    assert result.exit_code == 2
    assert "does not match this Faberon's defaults" in result.output
    assert "faberon init" in result.output


def test_serve_allowlist_ok(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """A stamped, reviewed allowlist lets serve start."""
    _serve_setup(tmp_path, monkeypatch, _SERVE_LOCAL)
    result = runner.invoke(cli.app, ["serve"])
    assert result.exit_code == 0


def test_serve_allowlist_invalid(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """serve validates the allowlist at startup instead of failing later on."""
    _serve_setup(tmp_path, monkeypatch, _SERVE_LOCAL)
    config_file = tmp_path / "config.toml"
    text = config_file.read_text()
    config_file.write_text(
        text.replace('program = "python"', 'program = "python"\nflgas = ["-I"]\n')
    )
    result = runner.invoke(cli.app, ["serve"])
    assert result.exit_code == 2
    assert "invalid command_allowlist" in result.output
    assert "Extra inputs are not permitted" in result.output


def test_serve_allowlist_duplicate(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """A duplicate allowlist entry fails at startup, not as a 500 later on."""
    _serve_setup(tmp_path, monkeypatch, _SERVE_LOCAL)
    config_file = tmp_path / "config.toml"
    config_file.write_text(
        config_file.read_text() + '[[command_allowlist]]\nprogram = "python"\n'
    )
    result = runner.invoke(cli.app, ["serve"])
    assert result.exit_code == 2
    assert "invalid command_allowlist" in result.output
    assert "duplicate command_allowlist" in result.output


def test_serve_requires_config(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """Without the required settings, serve points at `faberon init`."""
    monkeypatch.setenv("FABERON_CONFIG", str(tmp_path / "config.toml"))
    # No file at all: everything is missing.
    result = runner.invoke(cli.app, ["serve"])
    assert result.exit_code == 2
    assert "missing configuration: database_url, model" in result.output
    assert "faberon init" in result.output


@pytest.mark.parametrize(
    ("extra_config", "executor"),
    [(_SERVE_LOCAL, "local"), (_SERVE_SLURM, "slurm")],
)
def test_serve_prints_settings(
    tmp_path, monkeypatch: pytest.MonkeyPatch, extra_config: str, executor: str
):
    """The startup output shows what the server will run with."""
    _serve_setup(tmp_path, monkeypatch, extra_config)
    result = runner.invoke(cli.app, ["serve"])
    assert result.exit_code == 0
    assert f"executor: {executor}" in result.output
    assert "database: postgres:///faberon_test" in result.output
    assert "model:    test-model" in result.output

    # A partial file (the upgrade scenario): only the missing keys are named.
    (tmp_path / "config.toml").write_text(
        'database_url = "postgres:///faberon_test"\nmodel = "test-model"\n'
    )
    result = runner.invoke(cli.app, ["serve"])
    assert result.exit_code == 2
    assert "missing configuration: executor, experiment_root" in result.output


def test_serve_requires_executor(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """No executor in the config: serve refuses instead of guessing one."""
    _serve_setup(tmp_path, monkeypatch)
    result = runner.invoke(cli.app, ["serve"])
    assert result.exit_code == 2
    assert "missing configuration: executor" in result.output
    assert "faberon init" in result.output


def test_serve_slurm_required_settings(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """The Slurm executor needs an account and GPU cap in the config."""
    _serve_setup(tmp_path, monkeypatch, 'executor = "slurm"\n')
    result = runner.invoke(cli.app, ["serve"])
    assert result.exit_code == 2
    assert "slurm_account" in result.output
    assert "slurm_gpus" in result.output


def test_serve_slurm_image(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """Without a configured or default image, serve points at image build."""
    monkeypatch.setattr(
        cli.config, "DEFAULT_CONTAINER_IMAGE", str(tmp_path / "missing.sqsh")
    )
    _serve_setup(tmp_path, monkeypatch, _SERVE_SLURM, with_image=False)
    result = runner.invoke(cli.app, ["serve"])
    assert result.exit_code == 2
    assert "no container image" in result.output
    assert "faberon image build" in result.output


def test_serve_slurm_nonexisting_image(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """A container_image pointing at a missing file fails the preflight."""
    _serve_setup(
        tmp_path,
        monkeypatch,
        _SERVE_SLURM + f'container_image = "{tmp_path}/missing.sqsh"\n',
        with_image=False,
    )
    result = runner.invoke(cli.app, ["serve"])
    assert result.exit_code == 2
    assert "no container image" in result.output


def test_serve_slurm_no_pyxis(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """The Slurm executor without a container plugin fails the preflight."""
    _serve_setup(tmp_path, monkeypatch, _SERVE_SLURM)
    monkeypatch.setattr(slurm_mod, "pyxis_available", lambda: False)
    result = runner.invoke(cli.app, ["serve"])
    assert result.exit_code == 2
    assert "--container-image" in result.output


def test_image_build_missing_containerfile(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """A missing Containerfile fails with guidance."""
    config_file = tmp_path / "config.toml"
    config_file.write_text("")
    monkeypatch.setenv("FABERON_CONFIG", str(config_file))
    result = runner.invoke(
        cli.app, ["image", "build", "--containerfile", str(tmp_path / "missing")]
    )
    assert result.exit_code == 2
    assert "pass --containerfile" in result.output


def test_image_build_no_builder(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """Without docker or podman, the command prints the manual route."""
    from faberon import image as image_mod

    config_file = tmp_path / "config.toml"
    config_file.write_text("")
    monkeypatch.setenv("FABERON_CONFIG", str(config_file))
    monkeypatch.setattr(image_mod, "_get_builder", lambda: None)
    monkeypatch.setattr(cli.config, "DEFAULT_CONTAINER_IMAGE", str(tmp_path / "o.sqsh"))
    containerfile = tmp_path / "Containerfile"
    containerfile.write_text("FROM ubuntu:24.04\n")
    result = runner.invoke(
        cli.app, ["image", "build", "--containerfile", str(containerfile)]
    )
    assert result.exit_code == 2
    assert "no image builder" in result.output


def test_image_build_config(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """A successful build writes container_image; a re-run is idempotent."""
    from faberon import image as image_mod

    config_file = tmp_path / "config.toml"
    config_file.write_text("")
    monkeypatch.setenv("FABERON_CONFIG", str(config_file))
    output = tmp_path / "out.sqsh"
    containerfile = tmp_path / "Containerfile"
    containerfile.write_text("FROM ubuntu:24.04\n")

    def fake_build(containerfile, output):
        output.touch()
        image_mod._write_file_hash(containerfile, output)

    monkeypatch.setattr(image_mod, "build_image", fake_build)
    monkeypatch.setattr(cli.config, "DEFAULT_CONTAINER_IMAGE", str(output))
    result = runner.invoke(
        cli.app, ["image", "build", "--containerfile", str(containerfile)]
    )
    assert result.exit_code == 0
    assert "image ready" in result.output
    data = tomllib.loads(config_file.read_text())
    assert data["container_image"] == str(output)

    result = runner.invoke(
        cli.app, ["image", "build", "--containerfile", str(containerfile)]
    )
    assert "up to date" in result.output


def test_image_build_packaged_name(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """A packaged name resolves into the package: no checkout needed."""
    from faberon import image as image_mod

    config_file = tmp_path / "config.toml"
    config_file.write_text("")
    monkeypatch.setenv("FABERON_CONFIG", str(config_file))
    monkeypatch.setattr(cli.config, "DEFAULT_CONTAINER_IMAGE", str(tmp_path / "o.sqsh"))
    seen = []
    monkeypatch.setattr(
        image_mod,
        "build_image",
        lambda containerfile, output: seen.append(containerfile),
    )
    result = runner.invoke(
        cli.app, ["image", "build", "--containerfile", "Containerfile.python-cuda"]
    )
    assert result.exit_code == 0
    assert seen == [
        image_mod._get_default_containerfile().parent / "Containerfile.python-cuda"
    ]


def test_serve_executor_from_config(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """The executor comes from the config file."""
    captured = _serve_setup(tmp_path, monkeypatch, 'executor = "local"\n')
    result = runner.invoke(cli.app, ["serve"])
    assert result.exit_code == 0
    assert captured["args"][0].func is create_app_local
    assert "executor: local" in result.output


def test_serve_unknown_executor(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """An unrecognized executor in the config file is an error."""
    _serve_setup(tmp_path, monkeypatch, 'executor = "kubernetes"\n')
    result = runner.invoke(cli.app, ["serve"])
    assert result.exit_code == 2
    assert "unknown executor" in result.output


@pytest.mark.parametrize(
    "extra_config",
    [_SERVE_LOCAL, _SERVE_SLURM],
)
def test_serve_unix_socket(
    tmp_path, monkeypatch: pytest.MonkeyPatch, extra_config: str
):
    """Uvicorn gets only the configured socket, in a private directory."""
    captured = _serve_setup(tmp_path, monkeypatch, extra_config)
    result = runner.invoke(cli.app, ["serve"])
    assert result.exit_code == 0
    socket_path = tmp_path / "state" / "faberon.sock"
    assert captured["kwargs"]["uds"] == str(socket_path)
    assert "host" not in captured["kwargs"]
    assert "port" not in captured["kwargs"]
    assert (socket_path.parent.stat().st_mode & 0o777) == 0o700


def test_serve_socket_must_be_under_state_dir(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    """A socket outside the private state directory is rejected."""
    _serve_setup(tmp_path, monkeypatch, _SERVE_LOCAL)
    config_file = tmp_path / "config.toml"
    config_file.write_text(
        config_file.read_text().replace(
            f'socket_path = "{tmp_path}/state/faberon.sock"',
            f'socket_path = "{tmp_path}/outside.sock"',
        )
    )
    result = runner.invoke(cli.app, ["serve"])
    assert result.exit_code == 2
    assert "socket_path must name a socket file under state_dir" in result.output


@pytest.mark.parametrize(
    "extra_config",
    [_SERVE_LOCAL, _SERVE_SLURM],
)
def test_serve_no_recover(tmp_path, monkeypatch: pytest.MonkeyPatch, extra_config: str):
    """--no-recover is forwarded to the app factory."""
    captured = _serve_setup(tmp_path, monkeypatch, extra_config)
    result = runner.invoke(cli.app, ["serve", "--no-recover"])
    assert result.exit_code == 0
    assert captured["args"][0].keywords == {"no_recover": True}


def _init_env(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """Isolate `init` from the developer's real setup; return the config path."""
    config_file = tmp_path / "config.toml"
    monkeypatch.setenv("FABERON_CONFIG", str(config_file))
    monkeypatch.setattr(cli, "_POSTGRES_ENV_PATH", tmp_path / "postgres.env")
    monkeypatch.setattr(cli, "_probe_db", lambda url: None)
    monkeypatch.setattr(cli, "_ensure_schema", lambda url, migrate=False: None)
    return config_file


def test_init_db_default_from_postgres_env(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """A no-sudo Postgres install's postgres.env provides the URL default."""
    config_file = _init_env(tmp_path, monkeypatch)
    (tmp_path / "postgres.env").write_text(
        "# Generated by scripts/db/install-postgres-no-sudo.sh.\n"
        'export PATH="/x/bin:\\$PATH"\n'
        'export FABERON_PG_PREFIX="/x"\n'
        'export FABERON_PG_URL="postgres://someuser:secret123@localhost:13579/faberon"\n'
    )
    result = runner.invoke(cli.app, ["init"], input="\ntest-model\nlocal\n\n\n")
    assert result.exit_code == 0
    data = tomllib.loads(config_file.read_text())
    assert (
        data["database_url"] == "postgres://someuser:secret123@localhost:13579/faberon"
    )
    # The password is never shown: the prompt displays the masked URL.
    assert "secret123" not in result.output
    assert "someuser:***@localhost:13579" in result.output


def test_init_notes_unknown_provider(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """A provider without a credential prompt gets a note, not silence."""
    config_file = _init_env(tmp_path, monkeypatch)
    result = runner.invoke(cli.app, ["init"], input="\nanthropic:claude-x\nlocal\n\n\n")
    assert result.exit_code == 0
    assert "add the credentials needed for 'anthropic'" in result.output
    data = tomllib.loads(config_file.read_text())
    assert data["model"] == "anthropic:claude-x"
    assert "env" not in data


def test_init_writes_config(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """init writes a complete config file and never echoes the API key."""
    config_file = _init_env(tmp_path, monkeypatch)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")
    result = runner.invoke(cli.app, ["init"], input="\nopenrouter:x/y\n\nlocal\n\n\n")
    assert result.exit_code == 0
    # The key is never echoed to the terminal.
    assert "sk-test" not in result.output
    data = tomllib.loads(config_file.read_text())
    assert data["database_url"] == "postgres:///faberon"
    assert data["model"] == "openrouter:x/y"
    assert data["executor"] == "local"
    assert "api_token" not in data
    assert data["env"] == {"OPENROUTER_API_KEY": "sk-test"}
    # The file is written complete: every defaulted setting is spelled out.
    assert data["socket_path"].endswith(".local/share/faberon/faberon.sock")
    assert data["proposer_timeout"] == 600.0
    assert data["state_dir"].endswith(".local/share/faberon")
    assert data["command_allowlist"] == cli.config.DEFAULT_COMMAND_ALLOWLIST
    assert data["experiment_root"] == cli.config.DEFAULT_EXP_ROOT
    assert "inspected/edited manually" in result.output
    assert "faberon serve" in result.output


@pytest.mark.sbatch
def test_init_slurm(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """Slurm init validates and records the optional read-only data root."""
    from faberon import image as image_mod

    config_file = _init_env(tmp_path, monkeypatch)
    monkeypatch.setattr(slurm_mod, "pyxis_available", lambda: True)
    # Isolate from the machine's real default image so the offer fires.
    monkeypatch.setattr(
        cli.config, "DEFAULT_CONTAINER_IMAGE", str(tmp_path / "missing.sqsh")
    )

    def no_build(*args):
        raise image_mod.ImageBuildError("no builder in the test")

    monkeypatch.setattr(image_mod, "build_image", no_build)
    # Postgres URL (default), model, executor (default: slurm), account,
    # GPUs (default), data root (invalid then valid), repo root, image offer.
    result = runner.invoke(
        cli.app,
        ["init"],
        input=(f"\ntest-model\n\nacct01\n\n{tmp_path}/missing\n{tmp_path}\n\n\n"),
    )
    assert result.exit_code == 0
    data = tomllib.loads(config_file.read_text())
    assert data["executor"] == "slurm"
    assert data["slurm_account"] == "acct01"
    assert data["slurm_gpus"] == 1
    assert data["readonly_root"] == str(tmp_path)
    assert data["socket_path"].endswith(".local/share/faberon/faberon.sock")
    assert "api_token" not in data
    assert "env" not in data
    assert "does not exist" in result.output
    assert "lighter Python" in result.output
    assert "Containerfile.python-cuda" in result.output


@pytest.mark.sbatch
def test_init_slurm_offers_image_build(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """init offers to build the job image and registers it on success."""
    from faberon import image as image_mod

    config_file = _init_env(tmp_path, monkeypatch)
    monkeypatch.setattr(slurm_mod, "pyxis_available", lambda: True)
    output = tmp_path / "faberon.sqsh"
    monkeypatch.setattr(cli.config, "DEFAULT_CONTAINER_IMAGE", str(output))

    def fake_build(containerfile, out):
        out.touch()

    monkeypatch.setattr(image_mod, "build_image", fake_build)
    # Empty data root; the image offer is accepted with the default yes.
    result = runner.invoke(cli.app, ["init"], input="\ntest-model\n\nacct01\n\n\n\n\n")
    assert result.exit_code == 0
    assert "image ready" in result.output
    assert "lighter Python" in result.output
    assert "Containerfile.python-cuda" in result.output
    data = tomllib.loads(config_file.read_text())
    assert data["container_image"] == str(output)


@pytest.mark.no_sbatch
def test_init_defaults_to_local(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """Without sbatch, init defaults to the local executor."""
    config_file = _init_env(tmp_path, monkeypatch)
    result = runner.invoke(cli.app, ["init"], input="\ntest-model\n\n\n\n")
    assert result.exit_code == 0
    data = tomllib.loads(config_file.read_text())
    assert data["executor"] == "local"
    assert "slurm_account" not in data


def test_init_no_pyxis(tmp_path, monkeypatch):
    """sbatch without the container plugin: init defaults to local, with a note."""
    config_file = _init_env(tmp_path, monkeypatch)
    monkeypatch.setattr(cli.shutil, "which", lambda cmd: "/usr/bin/sbatch")
    monkeypatch.setattr(slurm_mod, "pyxis_available", lambda: False)
    result = runner.invoke(cli.app, ["init"], input="\ntest-model\n\n\n\n")
    assert result.exit_code == 0
    data = tomllib.loads(config_file.read_text())
    assert data["executor"] == "local"
    assert "pyxis" in result.output


def test_init_existing_command_allowlist(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """An operator's edited command_allowlist survives re-init untouched."""
    config_file = _init_env(tmp_path, monkeypatch)
    config_file.write_text(
        'api_token = "tok"\nmodel = "m"\nexecutor = "local"\n'
        '[[command_allowlist]]\nprogram = "python"\nflags = ["-I"]\n'
    )
    result = runner.invoke(cli.app, ["init"], input="\n\n\n\n\n")
    assert result.exit_code == 0
    data = tomllib.loads(config_file.read_text())
    assert data["command_allowlist"] == [{"program": "python", "flags": ["-I"]}]
    assert "inspected/edited manually" in result.output


def test_init_stamps_fresh_allowlist(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """A fresh default allowlist is stamped; a stamped table stays silent."""
    config_file = _init_env(tmp_path, monkeypatch)
    result = runner.invoke(cli.app, ["init"], input="\ntest-model\nlocal\n\n\n")
    assert result.exit_code == 0
    data = tomllib.loads(config_file.read_text())
    assert data["command_allowlist_stamp"] == cli.config.COMMAND_ALLOWLIST_STAMP
    result = runner.invoke(cli.app, ["init"], input="\n\n\n\n\n")
    assert result.exit_code == 0
    assert "command_allowlist changed" not in result.output


def test_init_allowlist_notes(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """A table without a matching stamp is kept and stamped as reviewed."""
    config_file = _init_env(tmp_path, monkeypatch)
    config_file.write_text(
        'api_token = "tok"\nmodel = "m"\nexecutor = "local"\n'
        '[[command_allowlist]]\nprogram = "python"\nflags = ["-I"]\n'
    )
    result = runner.invoke(cli.app, ["init"], input="\n\n\n\n\n")
    assert result.exit_code == 0
    assert "command_allowlist changed" in result.output
    assert "python.flags" in result.output
    assert "uv: only in the current defaults" in result.output
    assert "stamped as reviewed" in result.output
    data = tomllib.loads(config_file.read_text())
    assert data["command_allowlist"] == [{"program": "python", "flags": ["-I"]}]
    assert data["command_allowlist_stamp"] == cli.config.COMMAND_ALLOWLIST_STAMP


def test_init_allowlist_reviewed_stamp_silences(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    """A hand-set stamp marking the table reviewed silences the drift note."""
    config_file = _init_env(tmp_path, monkeypatch)
    stamp = cli.config.COMMAND_ALLOWLIST_STAMP
    config_file.write_text(
        'api_token = "tok"\nmodel = "m"\nexecutor = "local"\n'
        f'command_allowlist_stamp = "{stamp}"\n'
        '[[command_allowlist]]\nprogram = "python"\nflags = ["-I"]\n'
    )
    result = runner.invoke(cli.app, ["init"], input="\n\n\n\n\n")
    assert result.exit_code == 0
    assert "command_allowlist changed" not in result.output
    data = tomllib.loads(config_file.read_text())
    assert data["command_allowlist_stamp"] == stamp


def test_init_pristine_allowlist_offers_replacement(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    """A pristine outdated table can be replaced with the current defaults."""
    config_file = _init_env(tmp_path, monkeypatch)
    old = [{"program": "python", "flags": ["-I"]}]
    monkeypatch.setattr(
        cli.config,
        "COMMAND_ALLOWLIST_HISTORY",
        [cli.config.command_allowlist_hash(old)],
    )
    config_file.write_text(
        'api_token = "tok"\nmodel = "m"\nexecutor = "local"\n'
        '[[command_allowlist]]\nprogram = "python"\nflags = ["-I"]\n'
    )
    result = runner.invoke(cli.app, ["init"], input="y\n\n\n\n\n\n")
    assert result.exit_code == 0
    assert "Replace your command_allowlist" in result.output
    data = tomllib.loads(config_file.read_text())
    assert data["command_allowlist"] == cli.config.DEFAULT_COMMAND_ALLOWLIST
    assert data["command_allowlist_stamp"] == cli.config.COMMAND_ALLOWLIST_STAMP


def test_init_pristine_allowlist_declined(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """Declining the prompt keeps the table but stamps it as reviewed."""
    config_file = _init_env(tmp_path, monkeypatch)
    old = [{"program": "python", "flags": ["-I"]}]
    monkeypatch.setattr(
        cli.config,
        "COMMAND_ALLOWLIST_HISTORY",
        [cli.config.command_allowlist_hash(old)],
    )
    config_file.write_text(
        'api_token = "tok"\nmodel = "m"\nexecutor = "local"\n'
        '[[command_allowlist]]\nprogram = "python"\nflags = ["-I"]\n'
    )
    result = runner.invoke(cli.app, ["init"], input="\n\n\n\n\n\n")
    assert result.exit_code == 0
    data = tomllib.loads(config_file.read_text())
    assert data["command_allowlist"] == old
    assert data["command_allowlist_stamp"] == cli.config.COMMAND_ALLOWLIST_STAMP


def test_init_unstamped_copy_of_defaults_is_pristine(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    """A hand-written copy of the current defaults is pristine: prompt offered."""
    config_file = _init_env(tmp_path, monkeypatch)
    cli.config.write(
        config_file,
        {
            "api_token": "tok",
            "model": "m",
            "executor": "local",
            "command_allowlist": cli.config.DEFAULT_COMMAND_ALLOWLIST,
        },
        {},
    )
    result = runner.invoke(cli.app, ["init"], input="y\n\n\n\n\n\n")
    assert result.exit_code == 0
    assert "Replace your command_allowlist" in result.output
    data = tomllib.loads(config_file.read_text())
    assert data["command_allowlist_stamp"] == cli.config.COMMAND_ALLOWLIST_STAMP


def test_init_edited_allowlist_gets_no_prompt(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    """A hand-edited table never gets the replacement prompt."""
    config_file = _init_env(tmp_path, monkeypatch)
    config_file.write_text(
        'api_token = "tok"\nmodel = "m"\nexecutor = "local"\n'
        '[[command_allowlist]]\nprogram = "greet"\n'
    )
    result = runner.invoke(cli.app, ["init"], input="\n\n\n\n\n")
    assert result.exit_code == 0
    assert "command_allowlist changed" in result.output
    assert "Replace your command_allowlist" not in result.output


def test_init_reset_allowlist(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """--reset-allowlist restores the shipped defaults on an edited table."""
    config_file = _init_env(tmp_path, monkeypatch)
    config_file.write_text(
        'api_token = "tok"\nmodel = "m"\nexecutor = "local"\n'
        '[[command_allowlist]]\nprogram = "greet"\n'
    )
    result = runner.invoke(cli.app, ["init", "--reset-allowlist"], input="\n\n\n\n\n")
    assert result.exit_code == 0
    assert "Replace your command_allowlist" not in result.output
    data = tomllib.loads(config_file.read_text())
    assert data["command_allowlist"] == cli.config.DEFAULT_COMMAND_ALLOWLIST
    assert data["command_allowlist_stamp"] == cli.config.COMMAND_ALLOWLIST_STAMP


def test_init_root_custom_path(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """The experiment root prompt takes a custom path, for repos outside home."""
    config_file = _init_env(tmp_path, monkeypatch)
    repos = tmp_path / "repos"
    repos.mkdir()
    result = runner.invoke(cli.app, ["init"], input=f"\ntest-model\nlocal\n{repos}\n")
    assert result.exit_code == 0
    data = tomllib.loads(config_file.read_text())
    assert data["experiment_root"] == str(repos.resolve())


def test_init_root_missing_dir(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """A missing directory is rejected and the prompt retries."""
    config_file = _init_env(tmp_path, monkeypatch)
    result = runner.invoke(
        cli.app, ["init"], input=f"\ntest-model\nlocal\n/srv/repos\n{tmp_path}\n"
    )
    assert result.exit_code == 0
    assert "does not exist" in result.output
    data = tomllib.loads(config_file.read_text())
    assert data["experiment_root"] == str(tmp_path.resolve())


def test_init_root_tilde(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """The prompt accepts ~ and stores the resolved absolute path."""
    config_file = _init_env(tmp_path, monkeypatch)
    monkeypatch.setenv("HOME", str(tmp_path))
    result = runner.invoke(cli.app, ["init"], input="\ntest-model\nlocal\n~\n")
    assert result.exit_code == 0
    data = tomllib.loads(config_file.read_text())
    assert data["experiment_root"] == str(tmp_path.resolve())


def test_init_replaces_legacy_api_settings(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """Re-running init replaces TCP and bearer settings with a socket path."""
    config_file = _init_env(tmp_path, monkeypatch)
    config_file.write_text(
        'api_token = "keep-me"\napi_url = "http://127.0.0.1:8000"\n'
        'host = "127.0.0.1"\nport = 8000\n'
        'model = "test-model"\nexecutor = "local"\n'
    )
    result = runner.invoke(cli.app, ["init"], input="\n\n\n\n\n")
    assert result.exit_code == 0
    # Keys the sparse existing file lacked are reported as filled in.
    assert "filled in new settings:" in result.output
    assert "  socket_path = " in result.output
    assert "updating existing config" in result.output
    data = tomllib.loads(config_file.read_text())
    assert data["socket_path"] == cli.config.DEFAULT_SOCKET_PATH
    for key in cli._OBSOLETE_SETTINGS:
        assert key not in data
    assert data["model"] == "test-model"


def test_init_creates_missing_database(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """Server up, database missing: init creates it without asking."""
    config_file = _init_env(tmp_path, monkeypatch)
    probed: dict[str, str | None] = {"err": "database missing"}
    calls = []
    monkeypatch.setattr(cli, "_probe_db", lambda url: probed["err"])
    monkeypatch.setattr(cli, "_is_server_up", lambda url: None)

    def fake_create(url, pg_env):
        calls.append(url)
        probed["err"] = None

    monkeypatch.setattr(cli, "_create_db", fake_create)
    result = runner.invoke(cli.app, ["init"], input="\ntest-model\nlocal\n\n\n")
    assert result.exit_code == 0
    assert calls == ["postgres:///faberon"]
    assert "creating database" in result.output
    assert config_file.exists()


def test_init_requires_running_postgres(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """No server: init fails with guidance instead of writing anything."""
    config_file = _init_env(tmp_path, monkeypatch)
    monkeypatch.setattr(cli, "_probe_db", lambda url: "connection refused")
    monkeypatch.setattr(cli, "_is_server_up", lambda url: "connection refused")
    result = runner.invoke(cli.app, ["init"], input="\n")
    assert result.exit_code == 2
    assert "cannot connect to Postgres" in result.output
    assert "connection refused" in result.output
    assert not config_file.exists()


def test_init_fails_when_createdb_fails(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """Server up but the database still missing after createdb: init fails."""
    config_file = _init_env(tmp_path, monkeypatch)
    monkeypatch.setattr(cli, "_probe_db", lambda url: "database missing")
    monkeypatch.setattr(cli, "_is_server_up", lambda url: None)
    monkeypatch.setattr(cli, "_create_db", lambda url, pg_env: None)
    result = runner.invoke(cli.app, ["init"], input="\n")
    assert result.exit_code == 2
    assert "could not create the database" in result.output
    assert not config_file.exists()


def test_init_schema_mismatch(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """A database with no migration path: init fails before writing anything."""
    config_file = _init_env(tmp_path, monkeypatch)
    monkeypatch.setattr(
        cli,
        "_ensure_schema",
        lambda url, migrate=False: SchemaError(
            "the database is out-dated and does not have schema versioning "
            "& migration options"
        ),
    )
    result = runner.invoke(cli.app, ["init"], input="\n")
    assert result.exit_code == 2
    assert "the database schema does not match this Faberon version" in result.output
    assert "out-dated" in result.output
    assert "no migration path" in result.output
    assert not config_file.exists()


def test_init_schema_newer(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """A database from a newer Faberon: init advises upgrading, not recreating."""
    config_file = _init_env(tmp_path, monkeypatch)
    monkeypatch.setattr(
        cli,
        "_ensure_schema",
        lambda url, migrate=False: NewerSchemaError(
            "the database is at schema version 99, this Faberon expects 1"
        ),
    )
    result = runner.invoke(cli.app, ["init"], input="\n")
    assert result.exit_code == 2
    assert "the database schema does not match this Faberon version" in result.output
    assert "newer Faberon" in result.output
    assert "no migration path" not in result.output
    assert "discarded" not in result.output
    assert not config_file.exists()


def test_init_schema_operational_error(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """A database error during the schema check is not a schema mismatch."""
    config_file = _init_env(tmp_path, monkeypatch)
    monkeypatch.setattr(
        cli,
        "_ensure_schema",
        lambda url, migrate=False: psycopg.OperationalError("connection reset"),
    )
    result = runner.invoke(cli.app, ["init"], input="\n")
    assert result.exit_code == 2
    assert "could not verify the database schema" in result.output
    assert "connection reset" in result.output
    assert "schema does not match" not in result.output
    assert "discarded" not in result.output
    assert not config_file.exists()


def test_init_migrates_outdated_schema(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """init lets the schema check migrate, so upgrades keep their data."""
    _init_env(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(
        cli,
        "_ensure_schema",
        lambda url, migrate=False: calls.append(migrate) or None,
    )
    result = runner.invoke(cli.app, ["init"], input="\ntest-model\nlocal\n\n\n")
    assert result.exit_code == 0
    assert calls == [True]


def test_init_missing_required_setting(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """A prompted setting the wizard never sets is caught before writing."""
    config_file = _init_env(tmp_path, monkeypatch)
    monkeypatch.setattr(
        cli, "_PROMPTED_SETTINGS", [*cli._PROMPTED_SETTINGS, "ghost_setting"]
    )
    # The wizard completes; the end-of-init check fires before the write.
    result = runner.invoke(cli.app, ["init"], input="\ntest-model\nlocal\n\n\n")
    assert result.exit_code == 2
    assert "init did not set ghost_setting" in result.output
    assert not config_file.exists()


def test_serve_fails_on_schema_mismatch(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """serve refuses to start against a mismatched schema and points at init."""
    _serve_setup(tmp_path, monkeypatch, _SERVE_LOCAL)
    monkeypatch.setattr(
        cli,
        "_ensure_schema",
        lambda url, migrate=False: SchemaError("the database is at schema version 0"),
    )
    result = runner.invoke(cli.app, ["serve"])
    assert result.exit_code == 2
    assert "the database schema does not match this Faberon version" in result.output
    assert "faberon init" in result.output


def test_serve_schema_operational_error(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """serve reports a database error as such, not as a schema mismatch."""
    _serve_setup(tmp_path, monkeypatch, _SERVE_LOCAL)
    monkeypatch.setattr(
        cli,
        "_ensure_schema",
        lambda url, migrate=False: psycopg.OperationalError("connection reset"),
    )
    result = runner.invoke(cli.app, ["serve"])
    assert result.exit_code == 2
    assert "could not verify the database schema" in result.output
    assert "schema does not match" not in result.output
    assert "faberon init" not in result.output


def test_serve_never_migrates(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """serve only verifies the schema; init is the one that migrates."""
    _serve_setup(tmp_path, monkeypatch, _SERVE_LOCAL)
    calls = []
    monkeypatch.setattr(
        cli,
        "_ensure_schema",
        lambda url, migrate=False: calls.append(migrate) or None,
    )
    result = runner.invoke(cli.app, ["serve"])
    assert result.exit_code == 0
    assert calls == [False]


def test_list(api_client):
    """list renders a table with one row per campaign."""
    api_client[("GET", "/v0/campaigns")] = [_CAMPAIGN_INFO]
    result = runner.invoke(cli.app, ["list"])
    assert result.exit_code == 0

    # Header row
    assert "ID" in result.output
    assert "CREATED" in result.output
    assert "STATUS" in result.output
    assert "METRIC" in result.output
    assert "EXPS" in result.output
    assert "GPU-H" in result.output
    assert "BEST" in result.output
    assert "REPO" in result.output

    # Row carries the campaign's id, status, metric, progress, and repo path.
    assert CAMPAIGN_ID in result.output
    assert "active" in result.output
    assert "val_bpb" in result.output
    assert "2/3" in result.output
    assert "0.05/100" in result.output
    assert "1.42->1.1" in result.output
    assert "/tmp/my_repo" in result.output
    assert "2026-10-01 03:42" in result.output


def test_list_json(api_client):
    """list --json prints the raw CampaignInfo list."""
    api_client[("GET", "/v0/campaigns")] = [_CAMPAIGN_INFO]
    result = runner.invoke(cli.app, ["list", "--json"])
    assert result.exit_code == 0
    parsed = json.loads(result.output)
    assert parsed[0]["campaign"]["campaign_id"] == CAMPAIGN_ID


def test_show(api_client):
    """show renders one campaign's status, plan, and progress."""
    api_client[("GET", f"/v0/campaigns/{CAMPAIGN_ID}")] = _CAMPAIGN_INFO
    result = runner.invoke(cli.app, ["show", CAMPAIGN_ID])
    assert result.exit_code == 0
    assert CAMPAIGN_ID in result.output
    assert "status:   active" in result.output
    assert "metric:   val_bpb" in result.output
    assert "budget:   100.0 gpu-hours" in result.output
    assert "max exp:  3" in result.output
    assert "exp done: 2/3" in result.output
    assert "burned:   0.05/100 gpu-hours" in result.output
    assert "best:     1.42 -> 1.1" in result.output


def _no_best_info() -> dict:
    """The campaign fixture with no kept experiment yet."""
    return {
        **_CAMPAIGN_INFO,
        "progress": {**_PROGRESS, "best_metric": None},
    }


def test_list_baseline(api_client):
    """Without a kept experiment, 'list' shows the baseline performance."""
    api_client[("GET", "/v0/campaigns")] = [_no_best_info()]
    result = runner.invoke(cli.app, ["list"])
    assert result.exit_code == 0
    assert "baseline:1.42" in result.output
    assert "1.42->" not in result.output


def test_show_baseline(api_client):
    """Without a kept experiment, 'show' labels the baseline as best."""
    api_client[("GET", f"/v0/campaigns/{CAMPAIGN_ID}")] = _no_best_info()
    result = runner.invoke(cli.app, ["show", CAMPAIGN_ID])
    assert result.exit_code == 0
    assert "best:     baseline:1.42" in result.output


def test_show_json(api_client):
    """show --json prints the raw CampaignInfo."""
    api_client[("GET", f"/v0/campaigns/{CAMPAIGN_ID}")] = _CAMPAIGN_INFO
    result = runner.invoke(cli.app, ["show", CAMPAIGN_ID, "--json"])
    assert result.exit_code == 0
    parsed = json.loads(result.output)
    campaign = parsed["campaign"]
    plan = campaign["plan"]
    assert campaign["campaign_id"] == CAMPAIGN_ID
    assert parsed["status"] == "active"
    assert plan["metric"] == "val_bpb"
    assert plan["budget_gpu_hours"] == 100.0
    assert plan["max_experiments"] == 3


def _events_handler(request: httpx2.Request) -> httpx2.Response:
    # events.jsonl returns ndjson text, one JSON event per line.
    return httpx2.Response(200, text=json.dumps(_EVENT) + "\n")


def test_events(monkeypatch: pytest.MonkeyPatch):
    """Listing events is non-verbose by default."""
    monkeypatch.setattr(
        cli, "_make_client", lambda: _client_from_handler(_events_handler)
    )
    result = runner.invoke(cli.app, ["events", CAMPAIGN_ID])
    assert result.exit_code == 0
    assert "campaign.created" in result.output
    assert "plan accepted" in result.output
    # Non-verbose by default: no payload block.
    assert "payload" not in result.output


def test_events_json(monkeypatch: pytest.MonkeyPatch):
    """Listing events with --json prints the raw ndjson events."""
    monkeypatch.setattr(
        cli, "_make_client", lambda: _client_from_handler(_events_handler)
    )
    result = runner.invoke(cli.app, ["events", CAMPAIGN_ID, "--json"])
    assert result.exit_code == 0
    parsed = json.loads(result.output.strip())
    assert parsed["type"] == EventType.CAMPAIGN_CREATED.value


def test_events_after(monkeypatch: pytest.MonkeyPatch):
    """Listing events with --after sets the seq lower bound."""
    captured = {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured["after"] = request.url.params["after"]
        return httpx2.Response(200, text=json.dumps(_EVENT) + "\n")

    monkeypatch.setattr(cli, "_make_client", lambda: _client_from_handler(handler))
    result = runner.invoke(cli.app, ["events", CAMPAIGN_ID, "--after", "41"])
    assert result.exit_code == 0
    assert captured["after"] == "41"


def test_cancel(api_client):
    """A cancellation posts the reason and reports the request."""
    api_client[("POST", f"/v0/campaigns/{CAMPAIGN_ID}/cancel")] = {
        "campaign_id": CAMPAIGN_ID,
        "status": "cancel requested",
    }
    result = runner.invoke(
        cli.app, ["cancel", CAMPAIGN_ID, "--reason", "no longer needed"]
    )
    assert result.exit_code == 0
    assert "cancel requested" in result.output


def test_cancel_empty_reason(api_client):
    """An explicit empty --reason fails without prompting."""
    result = runner.invoke(cli.app, ["cancel", CAMPAIGN_ID, "--reason", "  "])
    assert result.exit_code == 2
    assert "empty" in result.output


def test_cancel_prompt(api_client, monkeypatch: pytest.MonkeyPatch):
    """With no reason flag, the prompt re-asks until the reason is non-empty."""
    api_client[("POST", f"/v0/campaigns/{CAMPAIGN_ID}/cancel")] = {
        "campaign_id": CAMPAIGN_ID,
        "status": "cancel requested",
    }
    answers = iter(["   ", "no longer needed"])
    monkeypatch.setattr(cli.typer, "prompt", lambda _p: next(answers))
    result = runner.invoke(cli.app, ["cancel", CAMPAIGN_ID])
    assert result.exit_code == 0
    assert "empty" in result.output
    assert "cancel requested" in result.output


def test_resume(api_client):
    """A resume post reports the request."""
    api_client[("POST", f"/v0/campaigns/{CAMPAIGN_ID}/resume")] = {
        "campaign_id": CAMPAIGN_ID,
        "status": "resume requested",
    }
    result = runner.invoke(cli.app, ["resume", CAMPAIGN_ID])
    assert result.exit_code == 0
    assert "resume requested" in result.output


def test_create(api_client, tmp_path):
    """A create submits the plan file and prints the campaign and workflow IDs."""
    api_client[("POST", "/v0/campaigns")] = {
        "campaign_id": CAMPAIGN_ID,
        "workflow_id": CAMPAIGN_ID,
    }
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(json.dumps(_PLAN))
    result = runner.invoke(cli.app, ["create", str(plan_file), str(tmp_path)])
    assert result.exit_code == 0
    assert CAMPAIGN_ID in result.output
    assert "workflow" in result.output


def test_successor(api_client):
    """`faberon successor` posts to the successor endpoint and prints the new IDs."""
    api_client[("POST", f"/v0/campaigns/{CAMPAIGN_ID}/successor")] = {
        "campaign_id": CAMPAIGN_ID,
        "workflow_id": CAMPAIGN_ID,
    }
    result = runner.invoke(
        cli.app,
        ["successor", CAMPAIGN_ID, "--budget-gpu-hours", "5", "--max-experiments", "2"],
    )
    assert result.exit_code == 0
    assert CAMPAIGN_ID in result.output
    assert "workflow" in result.output


def test_successor_posts_explicit_limits(monkeypatch: pytest.MonkeyPatch):
    """The body carries the fresh limits and a new campaign ID, not the old one."""
    captured = {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content)
        return httpx2.Response(
            201, json={"campaign_id": CAMPAIGN_ID, "workflow_id": CAMPAIGN_ID}
        )

    monkeypatch.setattr(cli, "_make_client", lambda: _client_from_handler(handler))
    result = runner.invoke(
        cli.app,
        [
            "successor",
            CAMPAIGN_ID,
            "--budget-gpu-hours",
            "5.5",
            "--max-experiments",
            "2",
            "--branch",
            "follow-up",
        ],
    )
    assert result.exit_code == 0
    assert captured["path"] == f"/v0/campaigns/{CAMPAIGN_ID}/successor"
    assert captured["body"]["budget_gpu_hours"] == 5.5
    assert captured["body"]["max_experiments"] == 2
    assert captured["body"]["branch"] == "follow-up"
    assert captured["body"]["campaign_id"] != CAMPAIGN_ID


def test_successor_requires_gpu_budget(api_client):
    """The GPU budget is a required option for a successor"""
    result = runner.invoke(
        cli.app, ["successor", CAMPAIGN_ID, "--max-experiments", "5"]
    )
    assert result.exit_code == 2
    assert "budget-gpu-hours" in result.output


def test_successor_requires_max_experiments(api_client):
    """The max experiments setting is required for a successor"""
    result = runner.invoke(
        cli.app, ["successor", CAMPAIGN_ID, "--budget-gpu-hours", "5"]
    )
    assert result.exit_code == 2
    assert "max-experiments" in result.output


def test_chat_uses_pi(monkeypatch: pytest.MonkeyPatch):
    """With the extension installed into Pi, `faberon chat` execs plain `pi`."""
    monkeypatch.setattr(cli.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
    captured = {}

    def fake_execvp(file, args):
        captured["args"] = args
        raise cli.typer.Exit(0)  # exec replaces the process; stop here

    monkeypatch.setattr(cli.os, "execvp", fake_execvp)
    result = runner.invoke(cli.app, ["chat", "--", "--help"])
    assert result.exit_code == 0
    # Typer strips the "--" separator; extra args arrive bare.
    assert captured["args"] == ["/usr/bin/pi", "--help"]


def test_chat_falls_back_to_shim(monkeypatch: pytest.MonkeyPatch):
    """Without `pi` on PATH, `faberon chat` falls back to the npm shim."""
    paths = {"faberon-chat": "/usr/bin/faberon-chat"}
    monkeypatch.setattr(cli.shutil, "which", paths.get)
    captured = {}

    def fake_execvp(file, args):
        captured["args"] = args
        raise cli.typer.Exit(0)  # exec replaces the process; stop here

    monkeypatch.setattr(cli.os, "execvp", fake_execvp)
    result = runner.invoke(cli.app, ["chat", "--version"])
    assert result.exit_code == 0
    assert captured["args"] == ["/usr/bin/faberon-chat", "--version"]


def test_chat_without_chat_installed(monkeypatch: pytest.MonkeyPatch):
    """No `pi` and no shim: install guidance, not a traceback."""
    monkeypatch.setattr(cli.shutil, "which", lambda cmd: None)
    result = runner.invoke(cli.app, ["chat"])
    assert result.exit_code == 2
    assert "pi install npm:@faberon/chat" in result.output
    assert "packages/chat" in result.output
    assert "npm install -g @faberon/chat" in result.output
    assert "Traceback" not in result.output
