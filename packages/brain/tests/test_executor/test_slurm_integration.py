"""Integration tests against a real Slurm cluster.

Unlike test_slurm_executor.py, these submit real jobs via sbatch and poll
sacct/squeue. They are skipped by default to avoid accidental job
submission. Opt in with FABERON_SLURM_INTEGRATION=1, typically on the
login node:

    FABERON_SLURM_INTEGRATION=1 uv run pytest -m slurm

These verify the Slurm contract the unit tests cannot: that the flags we
pass to sbatch/squeue/sacct/scancel are accepted and that real Slurm output
is parsed correctly.
"""

import os
import shlex
import subprocess
import time
import uuid
from pathlib import Path

import pytest

from faberon import config
from faberon.executor import JobState, SubmitRequest
from faberon.executor.slurm import SlurmExecutor

pytestmark = pytest.mark.slurm

_POLL_DEADLINE_S = 120
_POLL_INTERVAL_S = 1.0


@pytest.fixture
def executor(tmp_path) -> SlurmExecutor:
    account = config.slurm_account()
    # The slurm account exists or this test would have been skipped
    assert account is not None
    return SlurmExecutor(
        account=account,
        max_walltime=10,
    )


def _raw_slurm_state(job_id: str) -> str:
    """Best-effort diagnostic: what squeue/sacct report for the job right now."""
    squeue = subprocess.run(
        ["squeue", "-h", "-j", job_id, "-o", "%T"], capture_output=True, text=True
    ).stdout.strip()
    sacct = subprocess.run(
        ["sacct", "-X", "-j", job_id, "-P", "-o", "State,ExitCode,ElapsedRaw", "-n"],
        capture_output=True,
        text=True,
    ).stdout.strip()
    return f"squeue={squeue!r} sacct={sacct!r}"


def _wait_for_terminal(executor: SlurmExecutor, job_id: str) -> JobState:
    """Poll until the job reaches a terminal state, or time out."""
    deadline = time.monotonic() + _POLL_DEADLINE_S
    while time.monotonic() < deadline:
        info = executor.get_status(job_id)
        if info.state in (JobState.COMPLETED, JobState.FAILED, JobState.CANCELLED):
            return info.state
        time.sleep(_POLL_INTERVAL_S)
    raise AssertionError(
        f"job {job_id} did not finish within {_POLL_DEADLINE_S}s; "
        f"{_raw_slurm_state(job_id)}"
    )


def _request(
    command: str, key: str, output_path: str = "/tmp/faberon-it-%j.out"
) -> SubmitRequest:
    return SubmitRequest.model_validate(
        {
            "command": command,
            "submission_key": key,
            "walltime": 10,
            # %j expands to the Slurm job id.
            "output_path": output_path,
            # /tmp exists on every node, so --chdir succeeds anywhere.
            "cwd": "/tmp",
        }
    )


def test_submit_success(executor: SlurmExecutor):
    """A submitted job completes on the cluster with exit code 0."""
    key = f"test-true-{uuid.uuid4().hex[:8]}"
    job_id = executor.submit(_request("true", key)).job_id
    assert _wait_for_terminal(executor, job_id) == JobState.COMPLETED
    assert executor.get_status(job_id).exit_code == 0


def test_submit_failure(executor: SlurmExecutor):
    """A failing job returns with a nonzero exit code."""
    key = f"test-false-{uuid.uuid4().hex[:8]}"
    job_id = executor.submit(_request("false", key)).job_id
    assert _wait_for_terminal(executor, job_id) == JobState.FAILED
    assert executor.get_status(job_id).exit_code != 0


def test_terminal_jobs_report_elapsed(executor: SlurmExecutor):
    """Terminal status carries ElapsedRaw seconds; the budget depends on it."""
    key = f"test-elapsed-{uuid.uuid4().hex[:8]}"
    job_id = executor.submit(_request("sleep 2", key)).job_id
    _wait_for_terminal(executor, job_id)
    info = executor.get_status(job_id)
    assert info.elapsed_seconds is not None
    assert info.elapsed_seconds >= 2.0


def test_cancel(executor: SlurmExecutor):
    """Ensure that a cancellation request goes through correctly."""
    key = f"test-sleep-{uuid.uuid4().hex[:8]}"
    job_id = executor.submit(_request("sleep 300", key)).job_id
    executor.cancel(job_id)
    assert _wait_for_terminal(executor, job_id) == JobState.CANCELLED


def test_submit_same_key(executor: SlurmExecutor):
    """A duplicate submission key returns the same Slurm job id."""
    key = f"test-idem-{uuid.uuid4().hex[:8]}"
    first = executor.submit(_request("echo hello", key))
    second = executor.submit(_request("echo hello", key))
    assert first == second


@pytest.fixture(scope="module")
def container_image() -> str:
    """A small SIF on a filesystem the compute nodes can see.

    Builds docker://alpine:3 once into a cache dir under $HOME, which the
    deployment model assumes is shared with the compute nodes. The pull
    needs egress on the login node; without it (or without apptainer) the
    test skips. FABERON_TEST_CONTAINER_IMAGE overrides the path.
    """
    override = os.environ.get("FABERON_TEST_CONTAINER_IMAGE")
    if override:
        return override
    path = Path.home() / ".cache" / "faberon-tests" / "alpine-3.sif"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        result = subprocess.run(
            [
                "sh",
                "-lc",
                "module load Apptainer 2>/dev/null || true; "
                f"apptainer build {shlex.quote(str(path))} docker://alpine:3",
            ],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            pytest.skip(
                "cannot build the test image (no apptainer on the login node, "
                f"or no egress): {result.stderr.strip()}"
            )
    return str(path)


def test_apptainer_gpu(executor: SlurmExecutor, container_image: str, tmp_path):
    """A job on a compute node runs in Apptainer and sees the GPU via --nv.

    The command is the invocation the v0.4.0 sandboxing work plans to
    render: module load, then apptainer exec with the confinement flags.
    nvidia-smi is bound from the host by --nv and exits nonzero when no
    GPU is visible, so exit code 0 proves module load, container start,
    the network-off flags, and GPU passthrough all work on the node.

    The job log goes to tmp_path (the shared filesystem under cluster.sh)
    so a failure can show what apptainer said.
    """
    inner = (
        "module load Apptainer && "
        "apptainer exec --nv --net --network none --cleanenv --containall "
        f"{shlex.quote(container_image)} nvidia-smi"
    )
    key = f"test-apptainer-{uuid.uuid4().hex[:8]}"
    job_id = executor.submit(
        _request(
            f"sh -lc {shlex.quote(inner)}", key, str(tmp_path / f"{key}-%j.out")
        )
    ).job_id
    state = _wait_for_terminal(executor, job_id)
    log = tmp_path / f"{key}-{job_id}.out"
    tail = (
        log.read_text(errors="replace")[-4000:]
        if log.exists()
        else "<no job log produced>"
    )
    assert state == JobState.COMPLETED, f"job {job_id} log:\n{tail}"
    assert executor.get_status(job_id).exit_code == 0
