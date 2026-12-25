"""Slurm executor: real sbatch/sacct/scancel adapter."""

import dataclasses
import logging
import os
import shlex
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path

from .. import config
from .. import image as image_mod
from .protocol import (
    JobInfo,
    JobState,
    SubmitRequest,
    SubmitResult,
    _sanitize_job_id,
)
from .snapshot import export_snapshot, remove_snapshot

# Prefix keeps Faberon job names apart from unrelated jobs on a shared cluster
JOB_NAME_PREFIX = "faberon:"


def _get_scratch(repo: Path, submission_key: str) -> Path:
    """The job's writable scratch dir: outputs and the uv cache."""
    return repo / ".faberon" / "scratch" / _sanitize_job_id(submission_key)


logger = logging.getLogger(__name__)

# Slurm states grouped by how they map onto JobState
_LIVE_STATES = {
    "PENDING",
    "RUNNING",
    "CONFIGURING",
    "COMPLETING",
    "REQUEUED",
    "PREEMPTED",  # preempted jobs are requeued, so still live
}
_CANCELLED_STATES = {"CANCELLED", "REVOKED"}
_FAILED_STATES = {
    "FAILED",
    "TIMEOUT",
    "OUT_OF_MEMORY",
    "NODE_FAIL",
    "BOOT_FAIL",
    "DEADLINE",
}


@dataclasses.dataclass(frozen=True)
class ContainerSpec:
    """What a job needs to run in a container: the image plus the bind mounts.

    ``repo`` is the repo's real path and the mount destination; ``repo_source``
    is the disposable snapshot of the pinned commit actually mounted there.
    The live repo and its ``.git`` never enter the container.
    """

    image: str
    repo: str
    repo_source: str
    scratch: str
    readonly_mounts: tuple[str, ...] = ()


def _render_script(
    command: Sequence[str],
    *,
    drop_network: bool = False,
    home: str | None = None,
    uv_cache_dir: str | None = None,
    uv_python: str | None = None,
    cwd: str | None = None,
) -> str:
    script = "#!/bin/sh\n"
    script += "set -eu\n"  # fail loudly & early

    if home is not None:
        script += f"export HOME={shlex.quote(home)}\n"
    if uv_cache_dir is not None:
        script += f"export UV_CACHE_DIR={shlex.quote(uv_cache_dir)}\n"
    if uv_python is not None:
        script += f"export UV_PYTHON={shlex.quote(uv_python)}\n"
        script += "export UV_PYTHON_DOWNLOADS=never\n"
    if cwd is not None:
        script += f"cd {shlex.quote(cwd)}\n"
    quoted = " ".join(shlex.quote(a) for a in command)
    if drop_network:
        # Drop the job into an empty network namespace before its command runs.
        script += "exec unshare -n " + quoted + "\n"
    else:
        script += "exec " + quoted + "\n"
    return script


def _render_container_args(spec: ContainerSpec, *, gpus: int) -> list[str]:
    """The pyxis flags that confine one job."""
    mounts = [f"{spec.repo_source}:{spec.repo}"]
    mounts += [f"{path}:{path}:ro" for path in spec.readonly_mounts]
    # Scratch comes last, so it shadows its own subdirectory of the repo.
    mounts.append(f"{spec.scratch}:{spec.scratch}")
    args = [
        f"--container-image={spec.image}",
        "--no-container-mount-home",
        f"--container-mounts={','.join(mounts)}",
        # Root in the container's user namespace: needed for unshare -n.
        "--container-remap-root",
    ]
    if gpus > 0:
        # enroot's NVIDIA hook reads NVIDIA_VISIBLE_DEVICES from the container
        # environment; --container-env preserves it from the job environment,
        # where submit() sets it. The --export=ALL,var=val form gets batch
        # jobs killed on the reference cluster, so it is not used.
        args.append("--container-env=NVIDIA_VISIBLE_DEVICES")
    return args


def _render_sbatch(
    job_name: str,
    account: str,
    command: Sequence[str],
    *,
    cwd: str,
    output: str | None = None,
    gpus: int = 1,
    cpus: int = -1,
    memory: int = -1,
    time_limit: int,
    home: str | None = None,
    container: ContainerSpec | None = None,
) -> list[str]:
    args = [
        "sbatch",
        "--parsable",
        f"--account={account}",
        f"--job-name={job_name}",
    ]
    if gpus > 0:
        args.append(f"--gres=gpu:{gpus}")
    if cpus > 0:
        args.append(f"--cpus-per-task={cpus}")
    if memory > 0:
        args.append(f"--mem={memory}G")
    args += [f"--time={time_limit}", f"--chdir={cwd}"]
    if output is not None:
        args.append(f"--output={output}")
    drop_network = container is not None
    if drop_network:
        args += _render_container_args(container, gpus=gpus)
    uv_cache_dir = f"{container.scratch}/.uv-cache" if container is not None else None
    script = _render_script(
        command,
        drop_network=drop_network,
        home=home if container is not None else None,
        uv_cache_dir=uv_cache_dir,
        uv_python=config.job_python() if container is not None else None,
        cwd=cwd if container is not None else None,
    )
    args += ["--wrap", script]
    return args


def _parse_exit_code(exit_string: str) -> int | None:
    # expected exit_string is something like "exitcode:signal"
    try:
        return int(exit_string.split(":", 1)[0])
    except ValueError:
        return None


def _parse_sacct_line(line: str) -> tuple[str, str, str]:
    # expecting something like "state|exitcode:signal|elapsed_raw_seconds"
    fields = line.split("|", 2)
    assert len(fields) == 3
    return fields[0], fields[1], fields[2]


def _map_state(
    slurm_state: str,
    exit_string: str,
    elapsed_seconds: float | None = None,
) -> tuple[JobState, int | None, float | None]:
    """Map a sacct line to JobState, exit code, and elapsed seconds."""
    # Match by substring
    exit_code = _parse_exit_code(exit_string)
    if any(s in slurm_state for s in _CANCELLED_STATES):
        # cancelled: no meaningful app exit code
        return JobState.CANCELLED, None, elapsed_seconds
    if "COMPLETED" in slurm_state:
        code = exit_code if exit_code is not None else 0
        return JobState.COMPLETED, code, elapsed_seconds
    if any(s in slurm_state for s in _LIVE_STATES):
        # live jobs have no final elapsed yet
        return JobState.RUNNING, None, None
    if any(s in slurm_state for s in _FAILED_STATES):
        return JobState.FAILED, exit_code, elapsed_seconds
    raise ValueError(f"unrecognized Slurm state: {slurm_state!r}")


def pyxis_available() -> bool:
    """True when sbatch exposes the pyxis plugin's --container-image option."""
    if shutil.which("sbatch") is None:
        return False
    result = subprocess.run(["sbatch", "--help"], capture_output=True, text=True)
    return "--container-image" in result.stdout


class SlurmExecutor:
    """Executor backed by a local Slurm install.

    Runs on the login node, where sbatch/sacct/scancel are local subprocesses.
    Job state lives in Slurm, so submission_key idempotency survives restarts.
    """

    def __init__(
        self,
        account: str,
        *,
        container_image: str,
        max_gpus: int | None = None,
        max_walltime: int | None = None,
        job_cpus: int = -1,
        job_memory: int = -1,
    ) -> None:
        # jobs always run in the container.
        image = Path(container_image).expanduser()
        if not image.is_file():
            raise ValueError(f"container_image {image} does not exist or is not a file")
        self._account = account
        self._container_image = str(image)
        self._max_gpus = max_gpus
        self._max_walltime = max_walltime
        self._job_cpus = job_cpus
        self._job_memory = job_memory

    def _get_effective_walltime(self, request: SubmitRequest) -> int:
        """Clamp the request's walltime to the deployment-side cap, if set."""
        if self._max_walltime is None:
            return request.walltime
        if request.walltime > self._max_walltime:
            logger.warning(
                "job %s requested %d min, clamped to the deployment cap of %d",
                request.submission_key,
                request.walltime,
                self._max_walltime,
            )
        return min(request.walltime, self._max_walltime)

    def _get_effective_gpus(self, request: SubmitRequest) -> int:
        """Clamp the request's GPU count to the deployment-side cap, if set."""
        if self._max_gpus is None:
            return request.gpus
        if request.gpus > self._max_gpus:
            logger.warning(
                "job %s requested %d GPUs, clamped to the deployment cap of %d",
                request.submission_key,
                request.gpus,
                self._max_gpus,
            )
        return min(request.gpus, self._max_gpus)

    def submit(self, request: SubmitRequest) -> SubmitResult:
        job_name = JOB_NAME_PREFIX + request.submission_key
        gpus = self._get_effective_gpus(request)
        walltime = self._get_effective_walltime(request)
        existing = self._find_job_by_name(job_name)
        if existing is not None:
            return SubmitResult(job_id=existing, gpus=gpus, walltime=walltime)
        scratch = _get_scratch(Path(request.cwd), request.submission_key)
        # Scratch holds the job's outputs and its uv cache; private to the
        # submitting user.
        scratch.mkdir(parents=True, exist_ok=True)
        os.chmod(scratch, 0o700)
        # The job sees a disposable snapshot of its commit, never the live repo.
        snapshot = export_snapshot(
            Path(request.cwd), request.sha, request.submission_key
        )
        # Scrub the provider keys in [env]
        env = {
            key: value
            for key, value in os.environ.items()
            if key not in config.env_table()
        }
        # A uv.lock repo gets its environment synced inside the job image
        image_mod.sync_in_image(
            snapshot, Path(request.cwd), Path(self._container_image), env
        )
        container = ContainerSpec(
            image=self._container_image,
            repo=request.cwd,
            repo_source=str(snapshot),
            scratch=str(scratch),
            readonly_mounts=tuple(request.readonly_mounts),
        )
        if gpus > 0:
            # --container-env preserves NVIDIA_VISIBLE_DEVICES from the
            # submission environment, so the value must be present there.
            env["NVIDIA_VISIBLE_DEVICES"] = "all"
        else:
            # A login-shell value must not enable the NVIDIA hook for CPU jobs.
            env.pop("NVIDIA_VISIBLE_DEVICES", None)
        # The working directory is the snapshot
        result = subprocess.run(
            _render_sbatch(
                job_name,
                self._account,
                request.argv,
                cwd=request.cwd,
                output=request.output_path,
                gpus=gpus,
                cpus=self._job_cpus,
                memory=self._job_memory,
                time_limit=walltime,
                home=env.get("HOME"),
                container=container,
            ),
            capture_output=True,
            text=True,
            env=env,
        )
        if result.returncode != 0:
            raise RuntimeError(result.stderr.strip() or "sbatch failed")
        job_id = result.stdout.strip()
        if not job_id:
            raise RuntimeError("sbatch returned no job id")
        return SubmitResult(job_id=job_id, gpus=gpus, walltime=walltime)

    def get_status(self, job_id: str) -> JobInfo:
        live = self._get_squeue_state(job_id)
        if live is not None:
            return live
        return self._get_sacct_state(job_id)

    def cleanup(self, *, cwd: str, submission_key: str) -> None:
        """Remove the job's snapshot and uv cache. Scratch outputs and the log stay."""
        remove_snapshot(Path(cwd), submission_key)
        shutil.rmtree(
            _get_scratch(Path(cwd), submission_key) / ".uv-cache",
            ignore_errors=True,
        )

    def cancel(self, job_id: str) -> None:
        result = subprocess.run(["scancel", job_id], capture_output=True, text=True)
        if result.returncode == 0:
            return
        # Nonzero usually means the job already finished. Confirm via status;
        # if it is still live, the cancel genuinely failed.
        try:
            info = self.get_status(job_id)
        except KeyError:
            return
        if info.state == JobState.RUNNING:
            raise RuntimeError(result.stderr.strip() or "scancel failed")

    def _find_job_by_name(self, job_name: str) -> str | None:
        # Live jobs first (squeue), then completed (sacct).
        result = subprocess.run(
            ["squeue", "-h", "--name", job_name, "-o", "%i"],
            capture_output=True,
            text=True,
        )
        live = result.stdout.split()
        if live:
            return live[0]
        result = subprocess.run(
            ["sacct", "-X", "--name", job_name, "-P", "-o", "JobID", "-n"],
            capture_output=True,
            text=True,
        )
        done = result.stdout.split()
        if done:
            return done[0]
        return None

    def _get_squeue_state(self, job_id: str) -> JobInfo | None:
        result = subprocess.run(
            ["squeue", "-h", "-j", job_id, "-o", "%T"], capture_output=True, text=True
        )
        if not result.stdout.strip():
            return None
        return JobInfo(job_id=job_id, state=JobState.RUNNING, exit_code=None)

    def _get_sacct_state(self, job_id: str) -> JobInfo:
        result = subprocess.run(
            [
                "sacct",
                "-X",
                "-j",
                job_id,
                "-P",
                "-o",
                "State,ExitCode,ElapsedRaw",
                "-n",
            ],
            capture_output=True,
            text=True,
        )
        lines = result.stdout.strip().splitlines()
        if not lines:
            raise KeyError(job_id)
        slurm_state, exit_string, elapsed_raw = _parse_sacct_line(lines[0])
        state, exit_code, elapsed_seconds = _map_state(
            slurm_state, exit_string, float(elapsed_raw)
        )
        return JobInfo(
            job_id=job_id,
            state=state,
            exit_code=exit_code,
            elapsed_seconds=elapsed_seconds,
        )
