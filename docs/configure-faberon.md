## Faberon configuration

Faberon keeps its settings in one config file, written by the setup wizard:

```bash
faberon init
```

The wizard:

- generates the API token
- asks for the LLM model and the experiment repo root
- asks for the account and an optional read-only data root when on a Slurm cluster
- writes a default command allowlist (see below)
- creates the `faberon` database (requires a running Postgres)
- writes `~/.config/faberon/config.toml` with mode `0600` providing read/write access only to the owning account. Override the file location with the `FABERON_CONFIG` env var.

**Re-run `faberon init` after every upgrade**: it creates the database when missing and migrates its schema to this Faberon version when needed, keeping the data.

The wizard does not prompt for every default setting. Edit the config file directly to change any value.

### Settings

| Key | Meaning |
|---|---|
| `model` | LLM for the proposer, for example `openrouter:<provider>/<model>`. |
| `executor` | `slurm` or `local`. Default: `slurm` when `sbatch` has the pyxis container plugin, else `local`. |
| `slurm_account` | Slurm account to bill jobs to. Required with the Slurm executor. |
| `max_gpus` | Max GPUs a plan may request per job. Default: 1 on Slurm, the detected NVIDIA count locally. Requests above the cap are rejected at campaign creation. |
| `job_cpus` | CPU request. A positive integer, or `-1` to use the site's defaults. |
| `job_memory` | Memory request for jobs in GiB. A positive integer, or `-1` to use the site's defaults. |
| `container_image` | The container image file every Slurm job runs in. Required with the Slurm executor; see below. |
| `job_python` | Interpreter in the job image used for the dependency sync (default `/usr/bin/python3`). Must exist in the image; the venv is built by i and no login-node interpreter is involved. Set it when your image's Python lives elsewhere. |
| `readonly_root` | Allowlist root for a plan's `readonly_mounts` (datasets, weights a job may read). Unset: plans may not name data mounts. Entries may not overlap the experiment repo. |
| `host` | Address `faberon serve` binds to (default `127.0.0.1`). |
| `port` | Port `faberon serve` binds to (default `8000`). |
| `api_url` | Where clients reach the server. Default: derived from `host` and `port`, so it cannot drift from them. Only set it for remote access. |
| `api_token` | Bearer token guarding the API. |
| `database_url` | Postgres connection URL. |
| `experiment_root` | Campaigns may only use experiment repos under this directory (default: your home directory). Creation rejects a `repo_path` outside it. |
| `command_allowlist` | Per-program policy for a plan's `command` (see below). `faberon init` writes defaults and replaces an existing table only with your consent. Edit the `[[command_allowlist]]` entries directly. |

### CPU-only campaigns

Set `gpus = 0` in the plan. Slurm omits `--gres` and the NVIDIA container environment. `max_gpus = 0` restricts a deployment to CPU-only plans.

CPU-only jobs burn zero GPU-hours so the `budget_gpu_hours` condition becomes unused. The required `max_experiments` and per-job `walltime` remain hard bounds.

### Command allowlist

The `[[command_allowlist]]` tables define what a plan's `command` may run.

- One table per program. Anything not listed is rejected.
- Changes take effect on the next campaign creation, no restart needed.

```toml
[[command_allowlist]]
program = "python3"
flags = ["-I", "-O", "-u"]
value_flags = ["-X", "-W"]

[[command_allowlist]]
program = "uv"
subcommands = ["run"]
inner_command = true
```

- `subcommands` restricts the first argument (uv: only `run`; cargo: only `build`, `run`, `test`).
- `flags` are boolean switches, matched as exact tokens.
- `value_flags` take a value, either as the next token (`-X dev`) or with `=` (`--threads=4`). Values pass through unchecked: list only flags whose value is data, never an executable or a path.
- `needs_script` (default true) requires the command to run a script that exists in the experiment repo.
- `inner_command` (uv) validates the rest of the command line against this same allowlist.
- `allow_ddash` (default true) lets `--` end checking so the rest goes to the callee.

The checking rules behind these keys (what counts as a flag, a positional, or a script, and the make and uv edge cases) live in [command-allowlist.md](command-allowlist.md).

Drift handling for the default tables:

- `command_allowlist_stamp`: a hash of the shipped defaults, recorded when init writes the tables.
- When a later Faberon ships different defaults, `faberon serve` refuses to start until `faberon init` has reviewed the table once: init prints the differences, offers to replace the table if it matches a shipped default set untouched (y/N), and stamps it as reviewed either way.
- `faberon init --reset-allowlist` restores the shipped defaults at any time, whatever your tables contain.

### Container image

```bash
faberon image build
```

- Builds the job image from the reference [Containerfile.python](../packages/brain/src/faberon/containerfiles/Containerfile.python) (packaged with the brain) with docker, podman, or enroot; converts it for the cluster; writes `container_image` into the config.
- `faberon init` offers to run it. Re-run it whenever the Containerfile changes.
- One image per deployment: the union of the toolchains your campaigns use.
- For CUDA, build the bigger variant: `faberon image build --containerfile Containerfile.python-cuda` (CUDA toolkit plus Python and uv, a few GB; check your driver against [the file's header](../packages/brain/src/faberon/containerfiles/Containerfile.python-cuda) first).
- No image builder on the machine: the command prints a build-elsewhere recipe (see [internals.md](internals.md)).
- Custom toolchain or additional system packages: copy `Containerfile.python` for CPU-only jobs, or `Containerfile.python-cuda` when your jobs need CUDA. Edit the copy and build it with `faberon image build --containerfile <path>`.

For example, copy your chosen file to `Containerfile.custom` and append the system packages your experiments need:

```Dockerfile
RUN apt-get update && apt-get install -y --no-install-recommends \
        libgomp1 \
    && rm -rf /var/lib/apt/lists/*
```

Then build the custom image:

```bash
faberon image build --containerfile ./Containerfile.custom
```

Keep custom files to `FROM`/`RUN` when the login node must build them with the enroot backend. Other instructions need docker or podman.

What a job sees inside the container:

- No network.
- Not your provider keys: the config `[env]` credentials are scrubbed from the job environment.
- A writable, disposable snapshot of the experiment's commit, never the live repo.
- A committed `uv.lock` synced into the snapshot at submit (wheels only, no build code on the login node): every experiment runs exactly its locked packages. Change dependencies by committing a new lockfile.
- `uv run` uses the configured `job_python` used for that sync. Interpreter downloads are disabled, including when the repo has a `.python-version` file.
- Everything else belongs in the image (toolchain) or, for large slow-changing data, in the plan's `readonly_mounts` under a `readonly_root`.

Full build routes, rebuild procedure, dependency sync details, and container troubleshooting: [internals.md](internals.md).

### Provider keys

An `[env]` table in the config file holds credentials for your LLM provider. `faberon init` fills this in for OpenRouter and OpenAI-compatible providers:

```toml
[env]
OPENROUTER_API_KEY = "<key>"
```

or

```toml
[env]
OPENAI_BASE_URL = "<url>"
OPENAI_API_KEY = "<key>"
```

- Other providers: add the variables by hand.
- Values from the environment may be presented as default, but once written, the config file is the sole source of truth for provider credentials.

## Optional deployment knobs

- `proposer_timeout`: timeout (in seconds) for one proposer LLM call (default 600).
- `state_dir`: the local executor's private state directory (default `~/.local/share/faberon`). Holds one pid record per job for restart recovery.
- `max_time`: walltime cap in minutes; can only lower a plan's walltime, never raise it. Absent means no cap.
