# Technical background

Reference for operators and contributors who want to know how the pieces fit. Each section covers one subsystem's machinery and operations. 
Day-to-day setup lives in [install.md](install.md) and [configure-faberon.md](configure-faberon.md).

## The container stack

```
1. build, on the login node, once per toolchain change:

   Containerfile --> OCI image --> faberon.sqsh, on the shared fs
    (docker,        (portable       (login and compute nodes
     podman, or     source form)    see the same file)
     enroot backend)

2. submit, on the login node, for every job:

   git archive <sha> --> {repo}/.faberon/snapshots/<key>/   (tracked tree, no .git)
   uv sync (inside the job image) --> snapshots/<key>/.venv  (when uv.lock exists)
   sbatch --container-image=faberon.sqsh        <- the file built in step 1
          --container-mounts=snapshot:repo,scratch:scratch
          --no-container-mount-home --container-remap-root
          --container-env=NVIDIA_VISIBLE_DEVICES  (GPU jobs)

3. run, on the compute node, inside the container:

   Slurm's pyxis plugin mounts faberon.sqsh, the commit's snapshot
   (writable, disposable, at the repo's real path), and the scratch dir
   (writable) with enroot, then starts the job:
     CAN:    read and write its snapshot of the commit (its working
             directory), use its allocated GPUs, write the scratch dir
             (outputs, uv cache)
     CANNOT: see the live repo or its .git, see the user's home, reach the
             network, touch anything not mounted
     stdout lands in the host-side job log, so metric parsing is unaffected

4. cleanup, on the login node, when the job goes terminal:

   the snapshot dir and the job's uv cache are removed (the commit
   re-creates them on demand); scratch outputs and the job log stay.
   A workflow that errors mid-run cleans up too, once the job is terminal
```

Four pieces: an **OCI image** is what `docker build` makes from a Containerfile (the portable source form); a **squashfs** (`.sqsh`) is that image packed into one read-only file (what the cluster mounts); **enroot** converts and runs these unprivileged; **pyxis** is the Slurm plugin that starts each job inside the mounted image. Faberon touches only pyxis (sbatch flags) and the `.sqsh` file (`container_image`); docker and podman are image builders only and never run on compute nodes.

### How each property is enforced

- **Filesystem.** The job never mounts the live repo: the executor extracts the pinned commit with `git archive` into `{repo}/.faberon/snapshots/<key>/` and binds that snapshot, writable, at the repo's real path. Writable is safe because the snapshot is disposable: remap-root lets the job remount any bind it sees, so the boundary is absence, not mount flags. The per-job scratch dir binds writable at its real path, shadowing the empty placeholder inside the snapshot. The job's working directory is the snapshot root, so repo-relative scripts resolve as validated at campaign creation; outputs that must outlive the job belong in the scratch dir. `readonly_mounts` are the only real directories the job sees, and they stay remountable; the ownership mitigation lives in [design/v0.4.0.md](design/v0.4.0.md). `--no-container-mount-home` keeps home (SSH keys, API tokens) out. The batch script restores the submitting user's home path in `HOME` after pyxis's root remap, so `~/.cache` resolves at the same path as explicitly mounted caches without mounting home itself. The snapshot and the job's uv cache are removed when the job goes terminal, and a workflow that errors mid-run cleans up once the job is terminal; leftovers after a crash are safe to delete by hand.
- **Dependencies.** A repo with a `uv.lock` gets its environment synced into the snapshot at submit, inside the job image: a user-space enroot container mounts the snapshot at the repo's real path and runs `uv sync --locked --no-build --no-install-project --link-mode=copy --python <job_python>` with the image's own interpreter. The venv is built for the job's interpreter at the job-visible path (`{repo}/.venv`) by construction: no login-node Python, no version check, no shebang rewrite. The host network covers package downloads, and the shared uv cache mounts at its real path to stay warm. The environment is dependencies only (`--no-install-project`): the code runs from the snapshot, and a `[build-system]` repo never triggers a build backend. The venv is per-experiment and dies with the snapshot, and the sync copies files (`--link-mode=copy`) instead of hardlinking them out of the shared uv cache, so a job's in-place write to a package file cannot reach the login node's cache, later jobs, or the operator's own venvs. `--no-build` means wheels only ever unpack; sdist builds, which would execute package code, fail instead. `--locked` fails loudly on a stale lockfile: run `uv lock` and commit. `job_python` (default `/usr/bin/python3`) names the interpreter inside the image. In the job, the batch script exports `UV_CACHE_DIR` into the per-job scratch dir: uv initializes `$HOME/.cache/uv` even for a satisfied venv, and home is not mounted.
- **Environment.** The job inherits the submission environment minus the config's `[env]` table.
- **Network.** Pyxis has no network flag, so the executor renders `--container-remap-root` and wraps the command in `unshare -n`: the job drops into an empty network namespace before it starts.
- **GPU.** `NVIDIA_VISIBLE_DEVICES=all` goes into the sbatch submission environment, and `--container-env` carries it into the container, where enroot's NVIDIA hook mounts the driver. (The `--export=ALL,var=val` flag form kills batch jobs on the reference cluster.) Slurm's device cgroup still confines the job to its allocated GPUs.

### Operations summary

#### Build the image

- **Locally, no infrastructure:** `faberon image build`. On a cluster login node this takes the enroot backend: import the FROM image (`docker://`, needs egress and GNU parallel), writable container, `RUN` lines as root with the host network, atomic export. It reproduces `FROM` and `RUN`; other instructions need docker or podman.
- **On a workstation with a builder:** `podman build -t faberon-image:local -f packages/brain/src/faberon/containerfiles/Containerfile.python packages/brain/src/faberon/containerfiles/`, `podman save -o faberon-image.tar faberon-image:local`, copy the tar over, `enroot import -o <image-path> docker-archive://faberon-image.tar`.
- **No build at all:** reference image plus a `readonly_mounts` wheel cache (`uv pip download` on any networked machine, `uv pip install --no-index --find-links /wheels` in the job). Toolchain belongs in the image; data belongs in mounts.
- **Reuse:** an image for your toolchain already on the shared filesystem? Point `container_image` at it and skip the build.

Rebuilds are the same command; the export renames atomically onto the image path, so jobs never see a partial image. Each build records the Containerfile's sha256 next to the image, and the build skips when it matches to avoid recreating the same one. The hash covers the whole build: a pinned input only changes through a deliberate Containerfile edit.

#### Verify

`scripts/test/cluster.sh` on the login node runs the Slurm-marked tests on the real cluster, including the init-offer tests that run the real build path. One real `faberon image build` exercises the builder ladder.

#### Troubleshoot a failed job

Read the job log first: `{repo}/.faberon/<key>.out` (host-side, outside the container; metric parsing reads the same file). Then match the symptom:

| Symptom | Meaning |
|---|---|
| exit 11 | no GPU in the container (`NVIDIA_VISIBLE_DEVICES` not reaching the hook) |
| exit 12 | live repo leaked into the job (`.git` visible at the repo path) or the snapshot not writable |
| exit 13 | network reachable (network drop failed) |
| exit 14 | scratch not writable |
| exit 15 | data mount missing or writable (`readonly_mounts`) |
| `uv sync failed` at submit | the lockfile is stale (run `uv lock` and commit), a package ships no wheel (`--no-build` refuses sdist builds), or `job_python` missing in the image |
| `Failed to initialize cache` from uv in a job | uv always creates `$HOME/.cache/uv` and home is not mounted; the rendered batch script exports `UV_CACHE_DIR` into the scratch dir, so this means the job ran outside the rendered script |
| `pyxis: couldn't start container` | image path or a mount source missing on the compute node; put the sqsh and mounts on the shared filesystem, readable |
| `cat: .../<user>-groups: No such file or directory` | cosmetic site-hook noise; ignore |
| `nvidia-smi: No such file or directory` in the container | musl-based image (Alpine); the NVIDIA hook needs glibc, rebuild from `ubuntu:24.04` |
| `Invalid argument: ghcr.io/...` from `enroot import` | enroot's `docker://` rejects non-Hub registry refs on the reference cluster; install the tool with its own installer (the curl route, as in the packaged `Containerfile.python`) or build with docker/podman |
| `404 Not Found` on the manifest URL from `enroot import` | the image tag does not exist on the registry; probe candidates with `curl` against the manifest URL (200 = exists) and pick the newest `devel-ubuntu24.04` tag at or below the driver (commands in the `Containerfile.python-cuda` header) |
| `Command not found: nvidia-container-cli` during `enroot start` in a build | a CUDA base image's baked `NVIDIA_VISIBLE_DEVICES` fires the NVIDIA hook, which needs the CLI (absent on login nodes); the build passes `NVIDIA_VISIBLE_DEVICES=void` to disable the hook, and the executor sets `all` again at job time |
| job `CANCELLED` after ~2 s, no log | task-setup environment problem (the `--export=ALL,var=val` sbatch form kills batch jobs on the reference cluster); Faberon uses `--container-env` plus a subprocess-env value instead |
