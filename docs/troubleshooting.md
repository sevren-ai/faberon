# Troubleshooting

Procedures for when a running Faberon misbehaves.

## Campaign creation fails: `repo_path is outside experiment_root`

Campaigns are confined to experiment repos under `experiment_root`, a config setting prompted by `faberon init` that defaults to your home directory. Either move the repo under that root, or widen the root to the parent of your experiment repos (edit the config file or re-run `faberon init`). Then create the campaign again.

## Campaign creation fails: `must run a script that exists in the repo` or `flag ... is not allowed`

A plan's `command` is checked against the `[[command_allowlist]]` tables in the config file at creation. Interpreters (`python`, `bash`, `node`, and friends) must name a script that exists in the repo, committed before creation: Faberon runs committed code, so every experiment stays a git commit. The same error fires when the script path is wrong: a typo, a missing file, or a path outside the repo.

Anything not on the allowlist is rejected: inline code (`python -c`, `node -e`), module execution (`python -m`), and clustered flags (`python -Ic`; `make -j4`, which must be written `make -j 4`). Move the code into a script file in the repo and point the command at it. To allow a flag a campaign legitimately needs (for example `python -X dev`), add it to the program's `[[command_allowlist]]` entry in the config file; the change takes effect on the next campaign creation, no restart needed.

## `faberon init` cannot connect, but Postgres is running

On a no-sudo (login node) install, `FABERON_PG_URL` in `~/.config/faberon/postgres.env` may be missing the database password. 

Repair by re-running the installer while Postgres is up. It detects the missing password, resets it over the trust-authenticated unix socket, and rewrites the env file:

```bash
bash ~/.local/bin/start-postgres.sh   # if Postgres is not already running
bash install-postgres-no-sudo.sh      # re-run: repairs FABERON_PG_URL
```

Then re-run `faberon init`.

## `faberon init` reports a schema mismatch

The database was created by a different Faberon version and no migration path covers it. `faberon init` migrates older databases step by step when a path exists, but this error means there is no such migration path found. You'll have to backup your old data, then recreate the database. Note that existing campaign and ledger data will be lost if you don't manually backup!

```bash
bash scripts/db/drop-faberon-db.sh
faberon init
```

## Faberon reports the database is newer than this Faberon

You are running a Faberon older than the one that last wrote to the database, typically after a downgrade. The data is intact and the newer Faberon can read it. (Re)install that newer version (see "Upgrading Faberon" below). Do not recreate the database.

## Postgres broken after logout on a login node

Some login nodes run systemd-logind with `RemoveIPC=yes`, which deletes your IPC objects (including Postgres's `/dev/shm` segments) when your last session ends; some also kill leftover processes. Either way Postgres misbehaves after logout, and `pg_ctl` may still report the postmaster as running while connections fail.

Just restart it. The start script detects the broken state:

```bash
bash ~/.local/bin/start-postgres.sh
```

If you want Postgres to survive logout instead, ask your admin to enable linger for your user: `loginctl enable-linger <your-user>`.

## Safe restart and recovery

By default Faberon resumes every pending campaign workflow at startup (DBOS recovery). If a recovered workflow is what destabilized the cluster, that becomes a crash loop: recover, resubmit, kill, repeat. To break it, start in no-recover mode so no workflow resumes at boot, then act on campaigns one by one:

```bash
faberon serve --no-recover
faberon list                          # live status: active / ended / died
faberon resume <id>                   # resume one from its last checkpoint
faberon cancel <id>                   # or cancel one you do not want to run again
```

`resume` replays from the last checkpoint; it does not resubmit a job already submitted. A campaign whose workflow ended or died cannot be resumed in place: start a new campaign seeded from its best metric and head sha, which are recorded in the ledger.

## Upgrading Faberon

Upgrade the brain the same way you installed it. From PyPI:

```bash
uv tool upgrade faberon
```

From a source checkout: `uv tool install` builds a snapshot of the source, so `git pull` alone does not update the installed `faberon` command. Reinstall after every pull:

```bash
uv tool install --force packages/brain
```

After every upgrade, re-run `faberon init` to review your settings: it shows every current value as the prompt default, fills in keys the new version added, and re-checks the database.

Be careful when upgrading Faberon while you have an active campaign running. DBOS won't be able to recover the old workflow, and the campaign won't resume after starting the new version of Faberon.

Instead, such outdated campaigns will be forcefully ended with a stop reason `error`, naming the upgrade as the reason. The repo is then free for a new campaign right away: you can continue the research with a successor or an entire new campaign, starting from the best metric and head sha of the previous one.
