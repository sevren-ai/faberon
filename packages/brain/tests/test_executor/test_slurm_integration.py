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
import shutil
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
    """A small glibc enroot squashfs on a filesystem the compute nodes see.

    Imports docker://ubuntu:24.04 once into a cache dir under $HOME, which
    the deployment model assumes is shared with the compute nodes. The
    import needs enroot and GNU parallel on the login node (user-space
    installs under ~/.local/bin are honored) plus login-node egress;
    without them the test skips. The base must be glibc, not musl: the
    NVIDIA hook mounts host binaries such as nvidia-smi into the
    container. FABERON_TEST_CONTAINER_IMAGE overrides the path.
    """
    override = os.environ.get("FABERON_TEST_CONTAINER_IMAGE")
    if override:
        return override
    if not shutil.which("enroot"):
        pytest.skip("no enroot on the login node")
    path = Path.home() / ".cache" / "faberon-tests" / "ubuntu-24.04.sqsh"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        env["PATH"] = f"{Path.home()}/.local/bin:{env['PATH']}"
        result = subprocess.run(
            ["enroot", "import", "-o", str(path), "docker://ubuntu:24.04"],
            capture_output=True,
            text=True,
            env=env,
        )
        if result.returncode != 0:
            pytest.skip(
                "cannot import the test image (no GNU parallel on the login "
                f"node, or no egress): {result.stderr.strip()}"
            )
    return str(path)


def test_pyxis_container_confinement(
    executor: SlurmExecutor, container_image: str, tmp_path, monkeypatch
):
    """One job verifies the four confinement properties of the v0.4.0 sandbox.

    Mirrors what the Slurm executor will render, passed to sbatch through
    the PYXIS_* environment variables: a pre-imported squashfs, the repo
    bind-mounted read-only, a writable scratch dir, no home mount,
    remap-root so the job can drop its own network with unshare -n (pyxis
    on the reference cluster has no network flag), and the NVIDIA hook fed
    via --export plus --container-env. Distinct exit codes name the failed
    property: 11 no GPU, 12 repo writable, 13 network reachable, 14
    scratch not writable.

    The job log goes to tmp_path (the shared filesystem under cluster.sh)
    so a failure can show what the job said.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setenv("PYXIS_CONTAINER_IMAGE", container_image)
    monkeypatch.setenv("PYXIS_CONTAINER_MOUNTS", f"{repo}:/repo:ro,{scratch}:/work")
    monkeypatch.setenv("PYXIS_CONTAINER_MOUNT_HOME", "0")
    monkeypatch.setenv("PYXIS_CONTAINER_REMAP_ROOT", "1")
    monkeypatch.setenv("PYXIS_CONTAINER_ENV", "NVIDIA_VISIBLE_DEVICES")
    monkeypatch.setenv("NVIDIA_VISIBLE_DEVICES", "all")
    inner = (
        "nvidia-smi -L | grep -q 'GPU 0' || exit 11; "
        "touch /repo/faberon-ro-check 2>/dev/null && exit 12; "
        "getent hosts example.com >/dev/null 2>&1 && exit 13; "
        "touch /work/faberon-rw-check || exit 14"
    )
    key = f"test-pyxis-{uuid.uuid4().hex[:8]}"
    job_id = executor.submit(
        _request(
            f"unshare -n sh -c {shlex.quote(inner)}",
            key,
            str(tmp_path / f"{key}-%j.out"),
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
    assert executor.get_status(job_id).exit_code == 0, f"job {job_id} log:\n{tail}"
