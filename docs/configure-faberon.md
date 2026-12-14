## Faberon configuration

Faberon keeps its settings in one config file, written by the setup wizard.

```bash
faberon init
```

The wizard generates the API token, asks for the LLM model and the experiment repo root and, on a Slurm cluster, the account. It also writes a default command allowlist (see below).  It requires a running Postgres as it creates the `faberon` database. It also writes `~/.config/faberon/config.toml` with mode `0600`. If you want to change the location of this file, you can set an env var `FABERON_CONFIG`.

Re-run `faberon init` after every upgrade to keep the configuration up-to-date. It creates the `faberon` database when it is missing and migrates its schema to this Faberon version when needed, keeping the data.

Note that the wizard does not prompt for every single setting, and sometimes records defaults. Edit the config file directly to change any value.

### Settings

| Key | Meaning |
|---|---|
| `model` | LLM for the proposer, for example `openrouter:<provider>/<model>`. |
| `executor` | `slurm` or `local`. Default: `slurm` when `sbatch` is on `PATH`, else `local`. |
| `slurm_account` | Slurm account to bill jobs to. Required with the Slurm executor. |
| `slurm_gpus` | Max GPUs per job (default 1). Plans request GPUs per job via their `gpus` field; requests above this cap are rejected at campaign creation. Slurm executor only. |
| `host` | Address `faberon serve` binds to (default `127.0.0.1`). |
| `port` | Port `faberon serve` binds to (default `8000`). |
| `api_url` | Where clients reach the server. Default: derived from `host` and `port`, so it cannot drift from them. Only set it for remote access. |
| `api_token` | Bearer token guarding the API. |
| `database_url` | Postgres connection URL. |
| `experiment_root` | Campaigns may only use experiment repos under this directory (default: your home directory). Creation rejects a `repo_path` outside it. |
| `command_allowlist` | Per-program policy for a plan's `command` (see below). `faberon init` writes defaults and replaces an existing table only with your consent. Edit the `[[command_allowlist]]` entries directly. |

### Command allowlist

The `[[command_allowlist]]` tables define what a plan's `command` may run, one table per program:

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
- `value_flags` take a value, either as the next token (`-X dev`) or with `=` (`--threads=4`). The next-token form must not look like a flag (`make -j --eval=...` is rejected as make would parse `--eval` itself), and for programs without a script it must not contain `=` either. Values pass through unchecked, so list only flags whose value is data. A value that names an executable or a file, like uv's `--python`, lets a plan run code outside the repo.
- `needs_script` (default true) requires the command to run a script that exists in the experiment repo.
- `inner_command` (uv) validates the rest of the command line against this same allowlist.
- `allow_ddash` (default true) lets `--` end checking so the rest goes to the callee (cargo test). The default make entry sets it false: make still parses variable assignments after `--`.

Checking follows each program's own parsing. Interpreters are checked only up to the script; its arguments pass through. Programs without a script (make, cargo) accept flags anywhere on the command line, so every token is checked and bare tokens pass as positionals (make targets, cargo test filters). Positionals must not contain `=`: `make X:=...` is a variable assignment, which make expands as makefile code at parse time.

Anything not listed is rejected: unknown programs, inline code (`python -c`, `node -e`), module execution (`python -m`), and clustered flags (`python -Ic`, `make -j4`; write `make -j 4`). Changes take effect on the next campaign creation; no restart is needed.

When `faberon init` writes the default tables it also records `command_allowlist_stamp`, a hash of the shipped defaults. When a later Faberon ships different defaults, `faberon serve` refuses to start until you run `faberon init` once: init prints the differences between your tables and the new defaults, offers to replace them with the current defaults if they match a shipped default set untouched (y/N), and stamps them as reviewed either way. `faberon init --reset-allowlist` restores the shipped defaults at any time, whatever your tables contain.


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
