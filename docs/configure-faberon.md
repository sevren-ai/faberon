## Faberon configuration

Faberon keeps its settings in one config file, written by the setup wizard.

```bash
faberon init
```

The wizard generates the API token, asks for the LLM model and the experiment repo root and, on a Slurm cluster, the account. It then writes `~/.config/faberon/config.toml` with mode `0600`. Re-run `faberon init` after every upgrade to keep the configuration up-to-date.

The wizard requires a running Postgres. It creates the `faberon` database when it is missing and migrates its schema to this Faberon version when needed, keeping the data.

If you want to change the location of this file, you can set an env var `FABERON_CONFIG`.

### Settings

| Key | Meaning |
|---|---|
| `model` | LLM for the proposer, for example `openrouter:<provider>/<model>`. |
| `executor` | `slurm` or `local`. Default: `slurm` when `sbatch` is on `PATH`, else `local`. |
| `slurm_account` | Slurm account to bill jobs to. Required with the Slurm executor. |
| `slurm_gpus` | Max GPUs per job (default 1). Plans request GPUs per job via their `gpus` field; requests above this cap are rejected at campaign creation. Slurm executor only. |
| `container_image` | The container image file every Slurm job runs in. Required with the Slurm executor; see below. |
| `readonly_root` | Allowlist root for a plan's `readonly_mounts` (datasets, weights a job may read). Unset: plans may not name data mounts. |
| `host` | Address `faberon serve` binds to (default `127.0.0.1`). |
| `port` | Port `faberon serve` binds to (default `8000`). |
| `api_url` | Where clients reach the server. Default: derived from `host` and `port`, so it cannot drift from them. Only set it for remote access. |
| `api_token` | Bearer token guarding the API. |
| `database_url` | Postgres connection URL. |
| `experiment_root` | Campaigns may only use experiment repos under this directory (default: your home directory). Creation rejects a `repo_path` outside it. |

### Container image

```bash
faberon image build
```

Run this instruction from anywhere; the reference [Containerfile.python](containerfiles/Containerfile.python) is resolved against the repo, not your cwd. It builds the job image from the reference file (the lighter default; edit it to your toolchain) with docker, podman, or enroot, converts it for the cluster, and writes `container_image` into the config. `faberon init` offers to run it for you; re-run it whenever the Containerfile changes.

One image per deployment, carrying the union of the toolchains your campaigns use. The lighter Python image is the default; when you need CUDA, build the bigger union variant instead: `faberon image build --containerfile docs/containerfiles/Containerfile.python-cuda` (CUDA toolkit plus Python and uv, a few GB). Per-campaign images are future work; see [future.md](design/future.md).

If the machine has no image builder, the command prints a build-elsewhere recipe; the moving parts are explained in [internals.md](internals.md).

Jobs inside the container run with no network, so everything the experiment needs at runtime must be installed at build time. Large, slow-changing data (datasets, weights) is better given to the plan as `readonly_mounts` under a `readonly_root`.

For the full build routes, rebuild procedure, and container troubleshooting, see [internals.md](internals.md).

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

If you're using a different provider, you can add the variables needed by hand.

These env vars can be overridden with values from the environment, e.g.:

```bash
OPENROUTER_API_KEY=<other-key> faberon serve
```

## Optional deployment knobs

- `proposer_timeout`: timeout (in seconds) for one proposer LLM call (default 600).
- `state_dir`: the local executor's private state directory (default `~/.local/share/faberon`). Holds one pid record per job for restart recovery.
- `max_time`: walltime cap in minutes; can only lower a plan's walltime, never raise it. Absent means no cap.
