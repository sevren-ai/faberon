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

import shlex
import subprocess
import time
import uuid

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


def _request(command: str, key: str) -> SubmitRequest:
    return SubmitRequest.model_validate(
        {
            "argv": shlex.split(command),
            "submission_key": key,
            "walltime": 10,
            # %j expands to the Slurm job id.
            "output_path": "/tmp/faberon-it-%j.out",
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
