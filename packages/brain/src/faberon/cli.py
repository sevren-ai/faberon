"""Faberon CLI: steer campaigns from a shell."""

import contextlib
import functools
import json
import os
import shutil
import subprocess
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx2
import psycopg
import typer
from pydantic import ValidationError
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError
from typer import Argument, FileText, Option, echo

from . import __version__, config
from . import image as image_mod
from .executor import slurm as slurm_mod
from .ledger import SCHEMA_VERSION, NewerSchemaError, SchemaError, ensure_schema
from .schema import Event, ResearchPlan

_POSTGRES_ENV_PATH = Path("~/.config/faberon/postgres.env").expanduser()

# Settings init writes without prompting
_UNPROMPTED_SETTINGS = {
    "host": config.DEFAULT_HOST,
    "port": config.DEFAULT_PORT,
    "proposer_timeout": config.DEFAULT_PROPOSER_TIMEOUT,
    "state_dir": config.DEFAULT_STATE_DIR,
    "command_allowlist": config.DEFAULT_COMMAND_ALLOWLIST,
}

# Settings init asks about
_PROMPTED_SETTINGS = [
    "database_url",
    "model",
    "executor",
    "experiment_root",
]


def _get_required_settings(executor_name: str | None) -> list[str]:
    """Every key that should be in the config."""
    required = [
        *_PROMPTED_SETTINGS,
        *_UNPROMPTED_SETTINGS,
        "max_gpus",
        "job_cpus",
        "job_memory",
    ]
    if executor_name == "slurm":
        required += ["api_token", "slurm_account"]
    return required


def _missing_settings(settings: dict[str, Any], executor_name: str | None) -> list[str]:
    """Required keys that are absent or empty; zero is a configured value."""
    return [
        key
        for key in _get_required_settings(executor_name)
        if key not in settings or settings[key] is None or settings[key] == ""
    ]


def _print_chat_install_guidance() -> None:
    """Explain how to install the chat interface, then exit."""
    echo("the chat interface is not available from this install", err=True)
    echo("install it into Pi with one of:", err=True)
    echo("  pi install npm:@faberon/chat            (published)", err=True)
    echo("  pi install /path/to/faberon/packages/chat  (from source)", err=True)
    echo("or install the standalone shim: npm install -g @faberon/chat", err=True)
    raise typer.Exit(code=2)


def _ask(label: str, **kwargs):
    """A prefixed wizard question"""
    return typer.prompt(f" - {label}", **kwargs)


def _detect_local_gpus() -> int:
    """Count visible NVIDIA devices, returning zero when detection fails."""
    try:
        result = subprocess.run(
            ["nvidia-smi", "--query-gpu=uuid", "--format=csv,noheader"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except OSError, subprocess.TimeoutExpired:
        return 0
    if result.returncode != 0:
        return 0
    return sum(bool(line.strip()) for line in result.stdout.splitlines())


app = typer.Typer(
    help="Faberon: run autonomous ML research campaigns.",
    no_args_is_help=True,
)
image_app = typer.Typer(help="The Slurm job image.", no_args_is_help=True)
app.add_typer(image_app, name="image")


def _print_version(value: bool) -> None:
    if value:
        echo(f"faberon {__version__}")
        raise typer.Exit()


@app.callback()
def _main(
    version: bool = Option(
        False,
        "--version",
        help="Show the version and exit.",
        callback=_print_version,
        is_eager=True,
    ),
) -> None:
    pass


@contextlib.contextmanager
def _make_client() -> Iterator[httpx2.Client]:
    """Build an API client from the config file, or exit with guidance"""
    try:
        base_url = config.api_url()
        token = config.api_token()
    except config.ConfigError as exc:
        echo(str(exc), err=True)
        raise typer.Exit(code=2) from None
    if not token:
        echo(f"no API token in {config.config_path()}: run `faberon init`", err=True)
        raise typer.Exit(code=2)
    client = httpx2.Client(
        base_url=base_url,
        headers={"Authorization": f"Bearer {token}"},
        timeout=None,
    )
    try:
        yield client
    except httpx2.ConnectError:
        echo(f"Cannot reach the Faberon server at {base_url}", err=True)
        raise typer.Exit(code=1) from None
    finally:
        client.close()


def _check(response: httpx2.Response) -> httpx2.Response:
    """Return the response on success or explain/exit on error status"""
    if response.is_success:
        return response
    try:
        detail = response.json().get("detail")
    except json.JSONDecodeError:
        detail = None
    echo(f"error {response.status_code}:", err=True)
    if isinstance(detail, list):
        # FastAPI validation errors: one line per offending field.
        for err in detail:
            field = ".".join(str(loc) for loc in err.get("loc", []))
            echo(f"  {field}: {err.get('msg', 'invalid')}", err=True)
    else:
        echo(f"  {detail or response.text or 'request failed'}", err=True)
    raise typer.Exit(code=1)


@app.command("serve")
def serve(
    no_recover: bool = Option(
        False, "--no-recover", help="Do not resume pending workflows at startup."
    ),
) -> None:
    """Start the Faberon server, using the config file written by `faberon init`."""
    # Lazy loads to avoid startup costs for other commands.
    import uvicorn

    from .api.app import (
        GRACEFUL_SHUTDOWN_TIMEOUT,
        create_app_local,
        create_app_slurm,
    )

    factories = {"slurm": create_app_slurm, "local": create_app_local}
    settings = config.load()
    name = settings.get("executor")
    if name is not None and name not in factories.keys():
        echo(
            f"unknown executor {name!r}: expected one of {sorted(factories)}",
            err=True,
        )
        raise typer.Exit(code=2)
    missing = _missing_settings(settings, name)
    if missing:
        echo(f"missing configuration: {', '.join(missing)}", err=True)
        echo(f"run `faberon init` (config file: {config.config_path()})", err=True)
        raise typer.Exit(code=2)
    name = settings["executor"]
    if name == "slurm":
        image = Path(
            settings.get("container_image") or config.DEFAULT_CONTAINER_IMAGE
        ).expanduser()
        if not image.is_file():
            echo(f"no container image at {image}", err=True)
            echo("build it with: faberon image build", err=True)
            raise typer.Exit(code=2)
        if not slurm_mod.pyxis_available():
            echo(
                "sbatch has no --container-image option: the Slurm container "
                "plugin (pyxis) is not available",
                err=True,
            )
            echo(
                "a cluster without a container plugin cannot run campaigns; "
                "use the local executor",
                err=True,
            )
            raise typer.Exit(code=2)
    db_url = settings["database_url"]
    try:
        # Validate once at startup
        config.command_allowlist()
    except (config.ConfigError, ValidationError) as e:
        echo(f"invalid command_allowlist in {config.config_path()}: {e}", err=True)
        raise typer.Exit(code=2) from None
    if err := _probe_db(db_url):
        echo(f"cannot connect to Postgres at {_redact(db_url)}: {err}", err=True)
        echo(
            "start Postgres first (install guide, step A1 or B1); on a login "
            "node, Postgres only runs on the node where you started it "
            "(docs/troubleshooting.md)",
            err=True,
        )
        raise typer.Exit(code=2)
    if err := _ensure_schema(db_url, migrate=False):
        _print_schema_failure(
            err, repair_hint="run `faberon init` to inspect and repair the database"
        )
        raise typer.Exit(code=2)
    if _compile_allowlist_notes(settings):
        echo(
            f"the command_allowlist in {config.config_path()} does not match "
            "this Faberon's defaults; run `faberon init` to review",
            err=True,
        )
        raise typer.Exit(code=2)
    echo(f"executor: {name}")
    echo(f"database: {_redact(settings['database_url'])}")
    echo(f"model:    {settings['model']}")
    uvicorn.run(
        functools.partial(factories[name], no_recover=no_recover),
        host=settings["host"],
        port=int(settings["port"]),
        factory=True,
        timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_TIMEOUT,
    )


def _get_postgres_env() -> dict[str, str]:
    """The no-sudo Postgres settings (postgres.env), if any.

    The file has a fixed format written by install-postgres-no-sudo.sh:
    one ``export KEY="value"`` per line.
    """
    values: dict[str, str] = {}
    if not _POSTGRES_ENV_PATH.exists():
        return values
    for line in _POSTGRES_ENV_PATH.read_text().splitlines():
        line = line.strip()
        if line.startswith("#"):
            continue
        line = line.removeprefix("export ")
        key, sep, value = line.partition("=")
        if sep:
            values[key] = value.strip().strip('"')
    return values


def _redact(url: str) -> str:
    """The URL with any password masked, for display."""
    try:
        return make_url(url).render_as_string(hide_password=True)
    except ArgumentError:
        return url


def _prompt_secret(label: str, current: str) -> str:
    """Prompt for a secret without echoing it"""
    hint = ""
    if current:
        masked = f"...{current[-4:]}" if len(current) > 4 else "***"
        hint = f" [{masked}]"

    return (
        _ask(f"{label}{hint}", default="", show_default=False, hide_input=True)
        or current
    )


def _probe_db(db_url: str) -> str | None:
    """None when the database at the URL accepts a connection, else the error."""
    try:
        conn = psycopg.connect(db_url, connect_timeout=2)
        conn.close()
        return None
    except psycopg.OperationalError as exc:
        return " ".join(str(exc).split())


def _is_server_up(db_url: str) -> str | None:
    """None when the Postgres server is running, else the connection error."""
    maintenance = (
        make_url(db_url).set(database="postgres").render_as_string(hide_password=False)
    )
    return _probe_db(maintenance)


def _create_db(db_url: str, pg_env: dict[str, str]) -> None:
    """Create the database, keeping the URL's credentials."""
    search_path = os.environ.get("PATH", "")
    prefix = pg_env.get("FABERON_PG_PREFIX")
    if prefix:
        search_path = f"{prefix}/bin:{search_path}"
    createdb = shutil.which("createdb", path=search_path)
    if createdb is None:
        echo(
            "createdb not found: install Postgres and put its tools on PATH, "
            "then re-run `faberon init`",
            err=True,
        )
        return
    try:
        url = make_url(db_url)
    except ArgumentError:
        echo(f"cannot parse a database name from {db_url!r}", err=True)
        return
    # createdb takes no connection URL: pass the credentials as flags and
    # PGPASSWORD, and never prompt (-w). The no-sudo installer's generated
    # password is unknown to the user, so a prompt would stall init.
    args = [createdb, "-w"]
    if url.host:
        args += ["-h", url.host]
    if url.port:
        args += ["-p", str(url.port)]
    if url.username:
        args += ["-U", url.username]
    args.append(url.database or "faberon")
    env = dict(os.environ)
    if url.password:
        env["PGPASSWORD"] = url.password
    result = subprocess.run(args, capture_output=True, text=True, env=env)
    if result.returncode != 0:
        echo(f"Creating the DB failed: {result.stderr.strip()}", err=True)
        echo("is Postgres running? Ensure it is, then re-run `faberon init`", err=True)


def _ensure_schema(db_url: str, *, migrate: bool) -> SchemaError | psycopg.Error | None:
    """Verify the database schema, creating or migrating it when asked.

    Creates the tables on an empty database. When migrate is True, upgrades
    an outdated schema step by step, keeping the data. Returns the error
    when the database could not be verified or migrated, None when it has
    the correct schema after this call.
    """
    try:
        with psycopg.connect(db_url, autocommit=True) as conn:
            migrated_from = ensure_schema(conn, migrate=migrate)
    except (SchemaError, psycopg.Error) as exc:
        return exc
    if migrated_from is not None:
        echo(
            f"migrated the database schema from version {migrated_from} "
            f"to {SCHEMA_VERSION}"
        )
    return None


def _print_schema_failure(
    err: SchemaError | psycopg.Error, *, repair_hint: str
) -> None:
    """Explain a schema verification failure and how to recover from it.

    repair_hint covers a genuine schema mismatch. A database written by a
    newer Faberon and an operational database error get their own advice.
    """
    if isinstance(err, SchemaError):
        echo(
            f"the database schema does not match this Faberon version: {err}",
            err=True,
        )
        if isinstance(err, NewerSchemaError):
            echo(
                "the database was written by a newer Faberon: upgrade Faberon "
                "(docs/troubleshooting.md); recreating the database would "
                "discard intact data",
                err=True,
            )
        else:
            echo(repair_hint, err=True)
    else:
        message = " ".join(str(err).split())
        echo(f"could not verify the database schema: {message}", err=True)
        echo(
            "the database keeps its data: fix the database problem above, "
            "then retry (docs/troubleshooting.md)",
            err=True,
        )


def _compile_allowlist_notes(settings: dict[str, Any]) -> list[str]:
    """Drift notes when the config's allowlist does not match the shipped defaults.

    The notes only report the differences; init acts on them (replacement
    prompt or re-stamp) and serve refuses to start.
    """
    table = settings.get("command_allowlist")
    if not table:
        return []
    if settings.get("command_allowlist_stamp") == config.COMMAND_ALLOWLIST_STAMP:
        return []
    notes = [
        "note: the default command_allowlist changed since this config was "
        "written (or the table was written by hand); differences against "
        "the current defaults:"
    ]
    defaults = {entry["program"]: entry for entry in config.DEFAULT_COMMAND_ALLOWLIST}
    yours = {entry.get("program", "?"): entry for entry in table}
    for program in sorted(defaults.keys() | yours.keys()):
        if program not in yours:
            notes.append(f"  {program}: only in the current defaults")
        elif program not in defaults:
            notes.append(f"  {program}: only in your table")
        else:
            for key in sorted(defaults[program].keys() | yours[program].keys()):
                mine = yours[program].get(key)
                if mine != defaults[program].get(key):
                    notes.append(
                        f"  {program}.{key}: yours {mine!r}, "
                        f"defaults {defaults[program].get(key)!r}"
                    )
    return notes


def _is_pristine_allowlist(settings: dict[str, Any]) -> bool:
    """True when the allowlist matches a known shipped default set, untouched."""
    table = settings.get("command_allowlist")
    if not table:
        return False
    known = {config.COMMAND_ALLOWLIST_STAMP, *config.COMMAND_ALLOWLIST_HISTORY}
    return config.command_allowlist_hash(table) in known


@app.command("init")
def init(
    reset_allowlist: bool = Option(
        False,
        "--reset-allowlist",
        help="Replace the command allowlist with the shipped defaults, "
        "discarding your tables.",
    ),
) -> None:
    """Set up Faberon: write the config file and create the database.

    Requires a running Postgres.
    Generates the API token and records the model and executor settings.
    Writes a default command allowlist when the config has none. An existing
    one is kept, unless it matches a known shipped default set and the
    replacement prompt is accepted; a kept table is stamped as reviewed.
    --reset-allowlist restores the shipped defaults unconditionally.
    Verifies the database schema, migrating it to this Faberon version
    when needed.
    """
    path = config.config_path()
    try:
        existing = config.load()
    except config.ConfigError as exc:
        echo(str(exc), err=True)
        raise typer.Exit(code=2) from None
    if existing:
        echo(f"updating existing config at {path}")
    echo("press Enter to accept the proposed default shown in brackets []")
    if reset_allowlist:
        # Refilled with the shipped defaults and re-stamped below.
        existing.pop("command_allowlist", None)
    drifted = _compile_allowlist_notes(existing)
    if drifted:
        echo()
        for line in drifted:
            echo(line)
        if _is_pristine_allowlist(existing):
            answer = _ask(
                "Replace your command_allowlist with the current defaults? [y/N]",
                default="",
                show_default=False,
            )
            if answer.strip().lower().startswith("y"):
                # Refilled and re-stamped below.
                del existing["command_allowlist"]
        if "command_allowlist" in existing:
            # Kept table: stamp it as reviewed.
            existing["command_allowlist_stamp"] = config.COMMAND_ALLOWLIST_STAMP
            echo("keeping your table, stamped as reviewed")
    pg_env = _get_postgres_env()

    db_default = (
        pg_env.get("FABERON_PG_URL")
        or existing.get("database_url")
        or config.DEFAULT_DB_URL
    )
    db_url = (
        _ask(f"Postgres URL [{_redact(db_default)}]", default="", show_default=False)
        or db_default
    )
    if _probe_db(db_url) is not None:
        if (up_err := _is_server_up(db_url)) is not None:
            echo(
                f"cannot connect to Postgres at {_redact(db_url)}: {up_err}",
                err=True,
            )
            echo(
                "start Postgres first (install guide, step A1 or B1); if it is "
                "already running, check the URL's credentials "
                "(docs/troubleshooting.md)",
                err=True,
            )
            raise typer.Exit(code=2)
        echo(f"creating database for {_redact(db_url)}")
        _create_db(db_url, pg_env)
        if (err := _probe_db(db_url)) is not None:
            echo(
                f"could not create the database ({err}); create it with createdb, "
                "then re-run `faberon init`",
                err=True,
            )
            raise typer.Exit(code=2)
    if (err := _ensure_schema(db_url, migrate=True)) is not None:
        _print_schema_failure(
            err,
            repair_hint=(
                "there is no migration path for this database: recreate it "
                "(scripts/db/drop-faberon-db.sh, then re-run `faberon init`); "
                "the existing campaign and ledger data will be discarded"
            ),
        )
        raise typer.Exit(code=2)

    token = existing.get("api_token") or config.generate_token()
    model = _ask(
        "LLM model (for example openrouter:provider/model)",
        default=existing.get("model"),
    )
    env_values: dict[str, str] = dict(existing.get("env", {}))
    notes: list[str] = []
    if model.startswith("openrouter:"):
        key = _prompt_secret(
            "OpenRouter API key",
            env_values.get("OPENROUTER_API_KEY")
            or os.environ.get("OPENROUTER_API_KEY", ""),
        )
        if key:
            env_values["OPENROUTER_API_KEY"] = key
    elif model.startswith("openai:"):
        base = _ask(
            "OpenAI-compatible base URL",
            default=env_values.get("OPENAI_BASE_URL")
            or os.environ.get("OPENAI_BASE_URL", ""),
        )
        if base:
            env_values["OPENAI_BASE_URL"] = base
        key = _prompt_secret(
            "OpenAI-compatible API key",
            env_values.get("OPENAI_API_KEY") or os.environ.get("OPENAI_API_KEY", ""),
        )
        if key:
            env_values["OPENAI_API_KEY"] = key
    else:
        provider = "model"
        if ":" in model:
            provider = model.split(":")[0]
        notes.append(
            f"note: add the credentials needed for {provider!r} "
            "to the [env] section in the config file"
        )

    has_sbatch = shutil.which("sbatch") is not None
    has_pyxis = slurm_mod.pyxis_available() if has_sbatch else False
    if has_sbatch and not has_pyxis:
        notes.append(
            "note: sbatch is on PATH but shows no --container-image option "
            "(no pyxis plugin): the Slurm executor cannot run jobs here, "
            "so the default is local"
        )
    detected = "slurm" if has_pyxis else "local"
    executor = _ask(
        "Executor (slurm or local)",
        default=existing.get("executor") or detected,
    )
    if executor not in ("slurm", "local"):
        echo(f"unknown executor {executor!r}: expected slurm or local", err=True)
        raise typer.Exit(code=2)

    # Write all configuration settings
    values = {key: value for key, value in existing.items() if key != "env"}
    values.update(
        {
            "api_token": token,
            "database_url": db_url,
            "model": model,
            "executor": executor,
        }
    )
    added = []
    for key, default in _UNPROMPTED_SETTINGS.items():
        if key not in existing:
            added.append(key)
        values[key] = existing.get(key) or default
    # A freshly written default table is stamped here; an existing table was
    # stamped as reviewed in the drift check above.
    if "command_allowlist" not in existing:
        values["command_allowlist_stamp"] = config.COMMAND_ALLOWLIST_STAMP
    if executor == "slurm":
        values["slurm_account"] = _ask(
            "Slurm account",
            default=existing.get("slurm_account"),
        )
        legacy_gpus = values.pop("slurm_gpus", None)
        gpu_default = existing.get(
            "max_gpus", legacy_gpus if legacy_gpus is not None else 1
        )
        values["max_gpus"] = _ask(
            "Max GPUs per job", type=int, default=int(gpu_default)
        )
        for key, default in (("job_cpus", -1), ("job_memory", -1)):
            if key not in existing:
                added.append(key)
            values[key] = int(existing.get(key, default))
        while True:
            data_root_input = _ask(
                "Read-only data root (optional; datasets and caches)",
                default=existing.get("readonly_root") or "",
            )
            if not data_root_input:
                values.pop("readonly_root", None)
                break
            data_root = Path(data_root_input).expanduser().resolve()
            if data_root.is_dir():
                values["readonly_root"] = str(data_root)
                break
            echo(f"{data_root} does not exist; enter an existing directory")
    else:
        values.pop("slurm_account", None)
        values.pop("slurm_gpus", None)
        values.pop("readonly_root", None)
        for key, default in (("job_cpus", 1), ("job_memory", 4)):
            if key not in existing:
                added.append(key)
            values[key] = int(existing.get(key, default))
        gpu_default = existing.get("max_gpus")
        if gpu_default is None:
            gpu_default = _detect_local_gpus()
        values["max_gpus"] = _ask(
            "Max GPUs per job", type=int, default=int(gpu_default)
        )

    while True:
        root_input = _ask(
            "Experiment repo root (campaigns may only use repos under it)",
            default=existing.get("experiment_root") or config.DEFAULT_EXP_ROOT,
        )
        root = Path(root_input).expanduser().resolve()
        if root.is_dir():
            break
        echo(f"{root} does not exist; enter an existing directory")
    values["experiment_root"] = str(root)

    # The wizard must have set everything serve requires
    missing = _missing_settings(values, executor)
    if missing:
        echo(f"internal error: init did not set {', '.join(missing)}", err=True)
        raise typer.Exit(code=2)

    # With all answers in, write the config file.
    echo()
    if existing and added:
        echo("filled in new settings:")
        for key in added:
            if key == "command_allowlist":
                echo(f"  {key}: defaults for {len(values[key])} programs")
            else:
                echo(f"  {key} = {values[key]}")
    echo()
    config.write(path, values, env_values)
    echo(f"wrote {path} (private to your user)")
    echo(
        "the command_allowlist tables in this file define which programs and "
        "flags a campaign may run, and can be inspected/edited manually."
    )

    echo()
    for note in notes:
        echo(note)

    if executor == "slurm":
        image_path = Path(config.container_image()).expanduser()
        if not image_path.is_file():
            echo(
                "no container image yet; the default is the lighter Python "
                "image (Containerfile.python)"
            )
            echo(
                "for CUDA campaigns, build the union variant afterwards: "
                "faberon image build --containerfile Containerfile.python-cuda"
            )
            if typer.confirm("Build the lighter Python image now?", default=True):
                try:
                    image_mod.build_image(
                        image_mod._get_default_containerfile(), image_path
                    )
                except image_mod.ImageBuildError as exc:
                    echo(str(exc), err=True)
                else:
                    image_mod.register_in_config()
                    echo(f"image ready at {image_path}")
            else:
                echo(
                    "build it later with: faberon image build "
                    "(optionally --containerfile Containerfile.python-cuda)"
                )
    echo("start the server with: faberon serve")


@app.command("create")
def create_campaign(
    plan: FileText = Argument(..., help="JSON file with the research plan."),
    repo: Path = Argument(
        Path("."),
        help="Path to the target repo.",
        exists=True,
        dir_okay=True,
        file_okay=False,
        resolve_path=True,
    ),
    poll: float = Option(30.0, "--poll", "-p", help="Poll interval in seconds."),
    branch: str | None = Option(
        None,
        "--branch",
        "-b",
        help=(
            "Working branch to adopt or create. "
            "Defaults to a fresh faberon/<short-id> branch."
        ),
    ),
) -> None:
    """Submit a new campaign from a research plan."""
    try:
        data = json.load(plan)
    except json.JSONDecodeError as exc:
        echo(f"invalid JSON in {plan.name}: {exc}", err=True)
        echo("hint: no comments, no trailing commas, double quotes only.", err=True)
        raise typer.Exit(code=2) from None
    try:
        validated = ResearchPlan.model_validate(data)
    except ValidationError as exc:
        echo(f"invalid plan in {plan.name}:", err=True)
        for err in exc.errors():
            field = ".".join(str(loc) for loc in err["loc"])
            echo(f"  {field}: {err['msg']}", err=True)
        raise typer.Exit(code=2) from None
    payload = {
        "campaign_id": str(uuid4()),
        "plan": validated.model_dump(mode="json"),
        "repo_path": str(repo),
        "poll_interval_seconds": poll,
    }
    if branch is not None:
        payload["branch"] = branch
    with _make_client() as client:
        response = _check(client.post("/v0/campaigns", json=payload))
        created = response.json()
        echo(f"campaign: {created['campaign_id']}")
        echo(f"workflow: {created['workflow_id']}")


@app.command("successor")
def create_successor(
    campaign_id: UUID,
    budget_gpu_hours: float = Option(
        ..., "--budget-gpu-hours", help="Fresh GPU-hour budget for the successor."
    ),
    max_experiments: int = Option(
        ..., "--max-experiments", help="Fresh experiment cap for the successor."
    ),
    branch: str | None = Option(
        None,
        "--branch",
        "-b",
        help=(
            "Working branch for the successor."
            " Defaults to a fresh faberon/<short-id> branch."
        ),
    ),
) -> None:
    """Start a successor from a finished campaign's best kept commit."""
    payload: dict[str, object] = {
        "campaign_id": str(uuid4()),
        "budget_gpu_hours": budget_gpu_hours,
        "max_experiments": max_experiments,
    }
    if branch is not None:
        payload["branch"] = branch
    with _make_client() as client:
        response = _check(
            client.post(f"/v0/campaigns/{campaign_id}/successor", json=payload)
        )
        created = response.json()
        echo(f"campaign: {created['campaign_id']}")
        echo(f"workflow: {created['workflow_id']}")


@app.command("list")
def list_campaigns(
    as_json: bool = Option(False, "--json", "-j", help="Emit machine-readable JSON."),
) -> None:
    """List all campaigns with their live status."""
    with _make_client() as client:
        response = _check(client.get("/v0/campaigns"))
        infos = response.json()
        if as_json:
            echo(json.dumps(infos, indent=2))
            return
        header = (
            f"{'ID':<36}  {'CREATED':<16}  {'STATUS':<6}  {'METRIC':<12}  "
            f"{'EXPS':<7}  {'GPU-H':<12}  {'BEST':<16}  REPO"
        )
        echo(header)
        for info in infos:
            campaign = info["campaign"]
            created = datetime.fromisoformat(campaign["created_at"])
            exps, gpu_h, best = _get_progress_columns(info)
            line = (
                f"{campaign['campaign_id']}  "
                f"{created.strftime('%Y-%m-%d %H:%M')}  "
                f"{info['status']:<6}  "
                f"{campaign['plan']['metric']:<12}  "
                f"{exps:<7}  "
                f"{gpu_h:<12}  "
                f"{best:<16}  "
                f"{campaign['repo_path']}"
            )
            echo(line)


def _get_progress_columns(info: dict) -> tuple[str, str, str]:
    """The EXPS, GPU-H, and BEST list columns for one campaign."""
    progress = info["progress"]
    plan = info["campaign"]["plan"]
    exps = f"{progress['experiments_done']}/{plan['max_experiments']}"
    gpu_h = f"{progress['gpu_hours_burned']:g}/{plan['budget_gpu_hours']:g}"
    best = progress["best_metric"]
    if best is not None:
        best_s = f"{progress['baseline']:g}->{best:g}"
    else:
        best_s = f"baseline:{progress['baseline']:g}"
    return exps, gpu_h, best_s


@app.command("show")
def show_campaign(
    campaign_id: UUID,
    as_json: bool = Option(False, "--json", "-j", help="Emit machine-readable JSON."),
) -> None:
    """Show one campaign's status and plan."""
    with _make_client() as client:
        response = _check(client.get(f"/v0/campaigns/{campaign_id}"))
        info = response.json()
        if as_json:
            echo(json.dumps(info, indent=2))
            return
        campaign = info["campaign"]
        created = datetime.fromisoformat(campaign["created_at"])
        echo(f"campaign: {campaign['campaign_id']}")
        echo(f"created:  {created.strftime('%Y-%m-%d %H:%M')}")
        echo(f"repo:     {campaign['repo_path']}")
        echo(f"goal:     {campaign['plan']['goal']}")
        echo(f"metric:   {campaign['plan']['metric']}")
        echo(f"budget:   {campaign['plan']['budget_gpu_hours']} gpu-hours")
        echo(f"max exp:  {campaign['plan']['max_experiments']}")
        progress = info["progress"]
        max_exp = campaign["plan"]["max_experiments"]
        echo(f"exp done: {progress['experiments_done']}/{max_exp}")
        echo(
            f"burned:   {progress['gpu_hours_burned']:g}"
            f"/{campaign['plan']['budget_gpu_hours']:g} gpu-hours"
        )
        best = progress["best_metric"]
        if best is not None:
            echo(f"best:     {progress['baseline']:g} -> {best:g}")
        else:
            echo(f"best:     baseline:{progress['baseline']:g}")
        echo(f"status:   {info['status']}")
        if info["stop_reason"] is not None:
            echo(f"reason:   {info['stop_reason']}")


@app.command("events")
def show_events(
    campaign_id: UUID,
    follow: bool = Option(False, "--follow", "-f", help="Stream new events live."),
    after: int = Option(
        0, "--after", min=0, help="Skip events with seq up to this one."
    ),
    verbose: bool = Option(False, "--verbose", "-v", help="Show event details."),
    as_json: bool = Option(
        False, "--json", "-j", help="Emit raw events as JSONL, one per line."
    ),
) -> None:
    """Print the campaign's ledger. With ``--follow``, stream it live."""

    def _render(event: Event) -> str:
        return event.model_dump_json() if as_json else event.format(verbose=verbose)

    with _make_client() as client:
        if not follow:
            response = _check(
                client.get(
                    f"/v0/campaigns/{campaign_id}/events.jsonl",
                    params={"after": after},
                )
            )
            for line in response.text.splitlines():
                echo(_render(Event.model_validate_json(line)))
            return
        with client.stream(
            "GET",
            f"/v0/campaigns/{campaign_id}/events",
            params={"after": after},
        ) as stream:
            _check(stream)
            for line in stream.iter_lines():
                if line.startswith("data: "):
                    event = Event.model_validate_json(line.removeprefix("data: "))
                    echo(_render(event))


def _read_reason() -> str:
    """Prompt until the reason is non-empty."""
    while True:
        value = typer.prompt("Reason to cancel").strip()
        if value:
            return value
        echo("Reason must not be empty", err=True)


@app.command("cancel")
def cancel_campaign(
    campaign_id: UUID,
    reason: str | None = Option(
        None, "--reason", "-r", help="Why the campaign is cancelled."
    ),
) -> None:
    """Request cancellation of an active campaign."""
    if reason is None:
        reason = _read_reason()
    elif not reason.strip():
        echo("reason must not be empty", err=True)
        raise typer.Exit(code=2)
    with _make_client() as client:
        response = _check(
            client.post(
                f"/v0/campaigns/{campaign_id}/cancel",
                json={"reason": reason},
            )
        )
        echo(response.json()["status"])


@app.command("resume")
def resume_campaign(campaign_id: UUID) -> None:
    """Resume a pending campaign from its last checkpoint."""
    with _make_client() as client:
        response = _check(client.post(f"/v0/campaigns/{campaign_id}/resume"))
        echo(response.json()["status"])


@app.command(
    "chat",
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
)
def chat(ctx: typer.Context) -> None:
    """Start the Faberon Chat interface (a Pi session with the extension loaded).

    Extra arguments are passed through to Pi.
    """
    # Hand over to the installed chat interface. `pi install` (npm or a local
    # source path) registers the extension so plain `pi` auto-loads it; the
    # `faberon-chat` npm shim is the standalone alternative. Neither is set up
    # by this command.
    pi = shutil.which("pi")
    if pi is not None:
        os.execvp(pi, [pi, *ctx.args])
    shim = shutil.which("faberon-chat")
    if shim is not None:
        os.execvp(shim, [shim, *ctx.args])
    _print_chat_install_guidance()


@image_app.command("build")
def image_build(
    containerfile: Path = Option(
        image_mod._get_default_containerfile(),
        "--containerfile",
        help="The image definition to build (default: the lighter Python image).",
    ),
) -> None:
    """Build the job image and register it as container_image."""
    containerfile = image_mod.resolve_containerfile(containerfile)
    if not containerfile.is_file():
        echo(
            f"no {containerfile}: pass --containerfile with an existing file "
            "or a packaged name",
            err=True,
        )
        raise typer.Exit(code=2)
    output = Path(config.container_image()).expanduser()
    if image_mod.image_is_current(containerfile, output):
        echo(f"image is up to date at {output}")
        return
    echo(f"building the job image from {containerfile} ...")
    try:
        image_mod.build_image(containerfile, output)
    except image_mod.ImageBuildError as exc:
        echo(str(exc), err=True)
        raise typer.Exit(code=2) from None
    if image_mod.register_in_config():
        echo(f"wrote container_image to {config.config_path()}")
    echo(f"image ready at {output}")


def main() -> None:
    """Console entry point."""
    app()
