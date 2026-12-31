"""Integration tests against a real Slurm cluster.

Unlike test_slurm_executor.py, these submit real jobs via sbatch and poll
sacct/squeue. They are skipped by default to avoid accidental job
submission. Run them through scripts/test/cluster.sh on the login node:
every job's working directory is bind-mounted into a container, so the
tests need a basetemp on the shared filesystem, not the login node's /tmp.

These verify the Slurm contract the unit tests cannot: that the flags we
pass to sbatch/squeue/sacct/scancel are accepted and that real Slurm output
is parsed correctly.
"""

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
def executor(tmp_path, container_image: str) -> SlurmExecutor:
    account = config.slurm_account()
    # The slurm account exists or this test would have been skipped
    assert account is not None
    return SlurmExecutor(
        account=account,
        container_image=container_image,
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


def _git_repo(path: Path) -> str:
    """Make ``path`` a git repo with one commit; return the committed sha.

    The executor snapshots the request's sha with git archive, so the cwd of
    every submitted job must be a real repo.
    """
    (path / "README").write_text("integration test repo\n")
    for args in (
        ["init", "-b", "main"],
        ["add", "README"],
        ["-c", "user.email=t@example.com", "-c", "user.name=T", "commit", "-m", "init"],
    ):
        subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True)
    return subprocess.run(
        ["git", "-C", str(path), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _request(
    command: str,
    key: str,
    cwd: str,
    sha: str,
    output_path: str = "/tmp/faberon-it-%j.out",
) -> SubmitRequest:
    # cwd must be on the shared filesystem: the container bind-mounts a
    # snapshot of it as the job's repo and creates the scratch dir under it.
    return SubmitRequest.model_validate(
        {
            "argv": shlex.split(command),
            "submission_key": key,
            "walltime": 10,
            # %j expands to the Slurm job id.
            "output_path": output_path,
            "cwd": cwd,
            "sha": sha,
        }
    )


def test_submit_success(executor: SlurmExecutor, tmp_path):
    """A submitted job completes on the cluster with exit code 0."""
    key = f"test-true-{uuid.uuid4().hex[:8]}"
    sha = _git_repo(tmp_path)
    job_id = executor.submit(_request("true", key, str(tmp_path), sha)).job_id
    assert _wait_for_terminal(executor, job_id) == JobState.COMPLETED
    assert executor.get_status(job_id).exit_code == 0


def test_submit_failure(executor: SlurmExecutor, tmp_path):
    """A failing job returns with a nonzero exit code."""
    key = f"test-false-{uuid.uuid4().hex[:8]}"
    sha = _git_repo(tmp_path)
    job_id = executor.submit(_request("false", key, str(tmp_path), sha)).job_id
    assert _wait_for_terminal(executor, job_id) == JobState.FAILED
    assert executor.get_status(job_id).exit_code != 0


def test_terminal_jobs_report_elapsed(executor: SlurmExecutor, tmp_path):
    """Terminal status carries ElapsedRaw seconds; the budget depends on it."""
    key = f"test-elapsed-{uuid.uuid4().hex[:8]}"
    sha = _git_repo(tmp_path)
    job_id = executor.submit(_request("sleep 2", key, str(tmp_path), sha)).job_id
    _wait_for_terminal(executor, job_id)
    info = executor.get_status(job_id)
    assert info.elapsed_seconds is not None
    assert info.elapsed_seconds >= 2.0


def test_cancel(executor: SlurmExecutor, tmp_path):
    """Ensure that a cancellation request goes through correctly."""
    key = f"test-sleep-{uuid.uuid4().hex[:8]}"
    sha = _git_repo(tmp_path)
    job_id = executor.submit(_request("sleep 300", key, str(tmp_path), sha)).job_id
    executor.cancel(job_id)
    assert _wait_for_terminal(executor, job_id) == JobState.CANCELLED


def test_submit_same_key(executor: SlurmExecutor, tmp_path):
    """A duplicate submission key returns the same Slurm job id."""
    key = f"test-idem-{uuid.uuid4().hex[:8]}"
    sha = _git_repo(tmp_path)
    first = executor.submit(_request("echo hello", key, str(tmp_path), sha))
    second = executor.submit(_request("echo hello", key, str(tmp_path), sha))
    assert first == second


def test_pyxis_container_confinement(executor: SlurmExecutor, tmp_path):
    """One job verifies the container properties of the production render.

    The executor renders the pyxis flags and the unshare -n wrapper from
    the request alone: a git repo as cwd (the job sees a snapshot of its
    commit), a data dir as readonly_mounts. Distinct exit codes name the
    failed property: 11 no GPU, 12 the live repo leaks (.git visible), the
    working directory is wrong, or the snapshot is not writable, 13 network
    reachable, 14 scratch not writable, 15 data mount missing or writable.

    The job log goes to tmp_path (the shared filesystem under cluster.sh)
    so a failure can show what the job said.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    sha = _git_repo(repo)
    data = tmp_path / "data"
    data.mkdir()
    (data / "marker").write_text("ro\n")
    key = f"test-pyxis-{uuid.uuid4().hex[:8]}"
    scratch = repo / ".faberon" / "scratch" / key
    inner = (
        "nvidia-smi -L | grep -q 'GPU 0' || exit 11; "
        # The container starts in the mounted snapshot, without the live repo.
        f'test "$(pwd)" = {shlex.quote(str(repo))} || exit 12; '
        f"test ! -e {shlex.quote(str(repo))}/.git || exit 12; "
        f"touch {shlex.quote(str(repo))}/faberon-snapshot-check || exit 12; "
        "getent hosts example.com >/dev/null 2>&1 && exit 13; "
        f"touch {shlex.quote(str(scratch))}/faberon-rw-check || exit 14; "
        f"grep -q ro {shlex.quote(str(data / 'marker'))} || exit 15; "
        f"touch {shlex.quote(str(data))}/faberon-ro-check 2>/dev/null && exit 15; "
        # The last check's success case is a failing command; without this the
        # script exits 1 even when every check passed.
        "exit 0"
    )
    request = SubmitRequest.model_validate(
        {
            "argv": ["sh", "-c", inner],
            "submission_key": key,
            "walltime": 10,
            "output_path": str(tmp_path / f"{key}-%j.out"),
            "cwd": str(repo),
            "sha": sha,
            "readonly_mounts": [str(data)],
        }
    )
    job_id = executor.submit(request).job_id
    state = _wait_for_terminal(executor, job_id)
    log = tmp_path / f"{key}-{job_id}.out"
    tail = (
        log.read_text(errors="replace")[-4000:]
        if log.exists()
        else "<no job log produced>"
    )
    assert state == JobState.COMPLETED, f"job {job_id} log:\n{tail}"
    assert executor.get_status(job_id).exit_code == 0, f"job {job_id} log:\n{tail}"
    # The job's in-tree write landed in its disposable snapshot, not the repo.
    assert not (repo / "faberon-snapshot-check").exists()
