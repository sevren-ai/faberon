## Command allowlist: checking rules

A plan's `command` is checked at campaign creation against the operator's `[[command_allowlist]]` tables (the config reference is [configure-faberon.md](configure-faberon.md)). The goal is to run allowlisted program shapes on committed code instead of arbitrary code. Anything not explicitly allowed is denied, and checking follows each program's own parsing of its command line.

### Scripts and committed code

With `needs_script` (the default), the command must name a script that exists in the experiment repo and is tracked there at creation time. Arguments after the script belong to the script and are unchecked.

### Flags

`flags` are boolean switches matched as exact tokens. Clustered forms are rejected: `make -j4` and `python -Ic` must be written `make -j 4` and `python -I -c`. `value_flags` take a value as the next token (`-X dev`) or with `=` (`--threads=4`).

Values pass through unchecked, so a value must be data: a number, a name inside the committed project, a filter string. Never an executable or a file. uv's `--python` is the cautionary example: it names an interpreter, and uv executes whatever it names.

A separate-token value must not look like a flag: `make -j --eval=...` is rejected because make consumes only a numeric value after `-j` and would parse `--eval` itself. For programs without a script, it must not contain `=` either: `make -j X:=...` is rejected because the unconsumed token is parsed as a variable assignment, which make expands as makefile code at parse time.

### Scriptless programs and positionals

Without `needs_script` (make, cargo), flags are valid anywhere on the command line, so every token is checked. Bare tokens pass as positionals (make targets, cargo test filters), but they must not contain `=`: `make X:=...` is a variable assignment, expanded as makefile code at parse time, even when the variable is never used.

### `--`

With `allow_ddash` (default true), `--` ends checking and the rest goes to the callee (`cargo test -- --nocapture` reaches the test binary). The default make entry sets it false: make still parses variable assignments after `--`, so `make -- X:=...` would execute. `allow_ddash = false` rejects `--` in any mode.

### uv's inner command

With `inner_command`, the rest of the command line is validated against this same allowlist: `uv run python3 train.py` is revalidated as `python3 train.py`. An inner name that is not an allowlisted program must be a repo script (`uv run train.py`). A bare name that is not a `.py` script is a PATH lookup and rejected: `uv run pytest` and `uv run tool.sh` resolve outside the repo, even when a file with that name exists locally. Use a `.py` script or an explicit path (`uv run ./tool`).

For a uv project, the plan command is `uv run --frozen train.py`. `--frozen` pins the lockfile that submit synced into the job's snapshot, so the job never revalidates against the index (it has no network). Faberon sets `UV_PYTHON` to the configured `job_python` and disables interpreter downloads, so a `.python-version` file cannot select a different interpreter or trigger a download. For a repo with a `[build-system]` table, the command should be `uv run --no-sync train.py` instead.

### What is always rejected

Unknown programs, inline code (`python -c`, `node -e`), module execution (`python -m`, which runs code from outside the repo), clustered flags, and PATH lookups through uv. To run a tool that is not itself a repo script, wrap it in a committed script that calls its library API and point the command at the script.
