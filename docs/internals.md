# Technical background

Reference for operators and contributors who want to know how the pieces fit. Day-to-day instructions live in [install.md](install.md) and [configure-faberon.md](configure-faberon.md); design rationale lives in the design docs under [design/](design/).

## The job sandbox stack

With the Slurm executor, every experiment job runs in a container. The pipeline from image definition to running job:

Build the image once, on the login node:

```
Containerfile
    |  docker build (or podman)
    v
OCI image
    |  enroot import
    v
faberon.sqsh
```

`faberon.sqsh` lives on the shared filesystem, so the login node and all compute nodes see the same file. From then on, every job:

```
executor (in the brain)
    |  sbatch, with pyxis flags:
    |    --container-image=faberon.sqsh
    |    --container-mounts=repo:ro, scratch:rw
    |    --no-container-mount-home --container-remap-root
    v
Slurm assigns a compute node
    |
    v
pyxis + enroot start the job inside the mounted image
    |
    v
the job CAN:                          the job CANNOT:
  read the repo (read-only)             see the user's home
  use its allocated GPUs                reach the network
  write its scratch dir                 touch anything not mounted

its stdout still lands in the host-side job log
```

The pieces, in one sentence each:

- An **OCI image** is the standard container image format, what `docker build` produces from a Containerfile. It is the portable source form of the image.
- A **squashfs** (the `.sqsh` file) is a compressed, read-only filesystem packed into a single file. It is the compiled form of the image: the thing the cluster mounts when a job runs.
- **enroot** is NVIDIA's container tool for HPC. It converts the OCI image into the squashfs (`enroot import`) and provides the machinery that runs containers unprivileged.
- **pyxis** is the Slurm plugin that connects Slurm to enroot. It adds the `--container-image` family of options to sbatch/srun, so every job starts inside the mounted image.

Faberon talks to exactly two of these: pyxis (through sbatch flags) and the `.sqsh` file (the `container_image` config key). The rest is one-time setup machinery. Docker and podman never run on the compute nodes; they are image builders only.

### How each confinement property is achieved

- **Container start.** The executor puts pyxis flags on the sbatch line, starting with `--container-image` naming the pre-imported squashfs.
- **Filesystem.** `--container-mounts` binds the experiment repo read-only and the per-job scratch dir writable, at the same absolute paths as the host, so commands need no path translation. The scratch bind is listed after the repo bind so it shadows its subdirectory of the repo. `--no-container-mount-home` keeps the user's home (SSH keys, API tokens) out of the container.
- **Network.** Pyxis on the reference cluster has no network flag. The executor passes `--container-remap-root` (root inside the container's user namespace, no extra host privileges) and wraps the job command in `unshare -n`: the job drops into a fresh, empty network namespace before its command starts.
- **GPU.** The executor sets `NVIDIA_VISIBLE_DEVICES=all` in the sbatch submission environment, and `--container-env` preserves it into the container, where enroot's NVIDIA hook mounts the driver libraries and utilities. (The `--export=ALL,var=val` flag form gets batch jobs killed on the reference cluster.) Slurm's device cgroup still confines the job to its allocated GPUs.
- **Logs.** The job log is sbatch's `--output` redirect, written by the Slurm step daemon on the host, outside the container. Metric parsing is unaffected by the sandbox.
