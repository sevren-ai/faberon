"""Tests for the local executor against real subprocesses.

These spawn real, short-lived processes (``sleep``, ``true``, ``false``) and
exercise submission, status, walltime enforcement, cancel, idempotency, and
restart reconciliation. They run anywhere and stay fast: walltime and the
cross-restart wait are simulated with sub-second deadlines rather than real
minute-scale sleeps.
"""

import json
import logging
import os
import shlex
import signal
import subprocess
import time
import uuid

import pytest

from faberon.executor import JobState, SubmitRequest
from faberon.executor.local import LocalExecutor, _is_pid_alive

_POLL_DEADLINE_S = 10
_POLL_INTERVAL_S = 0.05


@pytest.fixture
def executor(tmp_path) -> LocalExecutor:
    return LocalExecutor(tmp_path / "state")


def _make_executor(state_dir, **kwargs) -> LocalExecutor:
    return LocalExecutor(state_dir, **kwargs)


def _request(command: str, key: str, *, walltime: int = 5) -> SubmitRequest:
    return SubmitRequest(
        argv=shlex.split(command),
        submission_key=key,
        walltime=walltime,
        output_path=f"/tmp/faberon-test-{key}.out",
        cwd="/tmp",
        sha="0" * 40,
    )


def _key() -> str:
    return f"test-{uuid.uuid4().hex[:8]}"


def _expire_deadline(state_dir, job_id: str) -> None:
    """Move the stored deadline to just about now, then let it pass."""
    record_path = state_dir / f"{job_id}.json"
    record = json.loads(record_path.read_text())
    record["deadline"] = time.time() + 0.1
    record_path.write_text(json.dumps(record))
    time.sleep(0.15)


def _wait_terminal(executor: LocalExecutor, job_id: str):
    deadline = time.monotonic() + _POLL_DEADLINE_S
    while time.monotonic() < deadline:
        info = executor.get_status(job_id)
        if info.state.is_terminal:
            return info
        time.sleep(_POLL_INTERVAL_S)
    raise AssertionError(f"job {job_id} did not finish within {_POLL_DEADLINE_S}s")


def _wait_for_death(pid: int) -> bool:
    """Poll until the pid is gone; False if it survives the deadline."""
    deadline = time.monotonic() + _POLL_DEADLINE_S
    while time.monotonic() < deadline:
        if not _is_pid_alive(pid):
            return True
        time.sleep(_POLL_INTERVAL_S)
    return False


def _wait_for_pidfile(path) -> int:
    """Poll until the wrapper writes its child's pid, then return it."""
    deadline = time.monotonic() + _POLL_DEADLINE_S
    while time.monotonic() < deadline:
        if path.exists() and path.read_text().strip():
            return int(path.read_text())
        time.sleep(_POLL_INTERVAL_S)
    raise AssertionError(f"pidfile {path} was not written within {_POLL_DEADLINE_S}s")


def _submit_orphaning_wrapper(executor: LocalExecutor, tmp_path) -> tuple[str, int]:
    """Submit a shell wrapper with a background child; return job id and child pid."""
    pidfile = tmp_path / "child.pid"
    job_id = executor.submit(
        _request(f"sh -c 'sleep 30 & echo $! > {pidfile}; wait'", _key())
    ).job_id
    child_pid = _wait_for_pidfile(pidfile)
    assert _is_pid_alive(child_pid)
    return job_id, child_pid


def test_success(executor: LocalExecutor):
    """A successful command completes with exit code 0."""
    job_id = executor.submit(_request("true", _key())).job_id
    info = _wait_terminal(executor, job_id)
    assert info.state == JobState.COMPLETED
    assert info.exit_code == 0


def test_failure(executor: LocalExecutor):
    """A failing command returns a nonzero exit code."""
    job_id = executor.submit(_request("false", _key())).job_id
    info = _wait_terminal(executor, job_id)
    assert info.state == JobState.FAILED
    assert info.exit_code != 0


def test_failure_after_child_is_reaped(executor: LocalExecutor, monkeypatch):
    """A child reaped before the first status poll retains its failure code."""
    real_popen = subprocess.Popen

    def spawn_reaped(*args, **kwargs):
        process = real_popen(*args, **kwargs)
        process.wait()
        return process

    monkeypatch.setattr(subprocess, "Popen", spawn_reaped)
    job_id = executor.submit(_request("false", _key())).job_id
    info = _wait_terminal(executor, job_id)
    assert info.state == JobState.FAILED
    assert info.exit_code == 1


def test_log_file_is_owner_only(executor: LocalExecutor, tmp_path):
    """The job log and its parent dir are not world-readable on a shared host."""
    out = tmp_path / "logs" / "job.out"
    request = SubmitRequest(
        argv=["echo", "secret"],
        submission_key=_key(),
        walltime=5,
        output_path=str(out),
        cwd=str(tmp_path),
        sha="0" * 40,
    )
    job_id = executor.submit(request).job_id
    _wait_terminal(executor, job_id)
    assert out.stat().st_mode & 0o077 == 0, oct(out.stat().st_mode)


def test_nonzero_exit(executor: LocalExecutor):
    """The job's own exit code is reported."""
    job_id = executor.submit(_request("sh -c 'exit 3'", _key())).job_id
    info = _wait_terminal(executor, job_id)
    assert info.state == JobState.FAILED
    assert info.exit_code == 3


def test_terminal_reports_elapsed(executor: LocalExecutor):
    """Ensure that elapsed_seconds is recorded properly."""
    job_id = executor.submit(_request("sleep 0.2", _key())).job_id
    info = _wait_terminal(executor, job_id)
    assert info.elapsed_seconds is not None
    assert info.elapsed_seconds >= 0.2


def test_output_file(executor: LocalExecutor, tmp_path):
    """The job's stdout/stderr log lands at the request's output_path."""
    key = _key()
    out = tmp_path / "repo" / ".faberon" / f"{key}.out"
    request = SubmitRequest(
        argv=["echo", "val_bpb: 1.10"],
        submission_key=key,
        walltime=5,
        output_path=str(out),
        cwd=str(tmp_path),
        sha="0" * 40,
    )
    job_id = executor.submit(request).job_id
    assert job_id == key
    _wait_terminal(executor, job_id)
    assert "val_bpb: 1.10" in out.read_text()


def test_runs_in_cwd(executor: LocalExecutor, tmp_path):
    """The job runs in the request's working directory, not the brain's."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "train.py").write_text("print('val_bpb: 1.0')\n")
    out = tmp_path / "job.out"
    request = SubmitRequest(
        argv=["python3", "train.py"],
        submission_key=_key(),
        walltime=5,
        output_path=str(out),
        cwd=str(repo),
        sha="0" * 40,
    )
    info = _wait_terminal(executor, executor.submit(request).job_id)
    assert info.state == JobState.COMPLETED
    assert "val_bpb: 1.0" in out.read_text()


def test_cancel(executor: LocalExecutor):
    """A cancelled job reports CANCELLED with elapsed seconds."""
    job_id = executor.submit(_request("sleep 30", _key())).job_id
    executor.cancel(job_id)
    info = executor.get_status(job_id)
    assert info.state == JobState.CANCELLED
    assert info.elapsed_seconds is not None


def test_walltime_enforcement(executor: LocalExecutor, tmp_path):
    """A job past its deadline is killed and reported FAILED."""
    key = _key()
    job_id = executor.submit(_request("sleep 30", key)).job_id
    # Simulate a nearly-expired deadline so the test does not sleep for minutes.
    record_path = tmp_path / "state" / f"{job_id}.json"
    record = json.loads(record_path.read_text())
    assert 0 < record["deadline"] - time.time() <= 5 * 60
    _expire_deadline(tmp_path / "state", job_id)
    info = executor.get_status(job_id)
    assert info.state == JobState.FAILED
    assert info.exit_code is not None and info.exit_code != 0


def test_walltime_grace_lets_job_clean_up(executor: LocalExecutor, tmp_path):
    """A job past its deadline gets SIGTERM first and can clean up."""
    ready, cleaned = tmp_path / "ready", tmp_path / "cleaned"
    script = f"trap 'touch {cleaned}; exit 0' TERM; echo $$ > {ready}; sleep 30 & wait"
    job_id = executor.submit(_request(f'sh -c "{script}"', _key())).job_id
    _wait_for_pidfile(ready)
    _expire_deadline(tmp_path / "state", job_id)
    # The clean exit on SIGTERM is still a walltime failure.
    assert executor.get_status(job_id).state == JobState.FAILED
    assert cleaned.exists()


def test_walltime_kills_group(executor: LocalExecutor, tmp_path):
    """A walltime kill signals the whole group."""
    job_id, child_pid = _submit_orphaning_wrapper(executor, tmp_path)
    _expire_deadline(tmp_path / "state", job_id)
    assert executor.get_status(job_id).state == JobState.FAILED
    assert _wait_for_death(child_pid)


def test_walltime_kill_permission(
    executor: LocalExecutor, tmp_path, monkeypatch, caplog
):
    """A failed cleanup signal after leader exit does not abort finalization."""
    real_killpg = os.killpg

    def killpg_with_permission_error(pid, sig):
        if sig == signal.SIGKILL:
            raise PermissionError(1, "Operation not permitted")
        real_killpg(pid, sig)

    monkeypatch.setattr(os, "killpg", killpg_with_permission_error)
    job_id, child_pid = _submit_orphaning_wrapper(executor, tmp_path)
    _expire_deadline(tmp_path / "state", job_id)
    with caplog.at_level(logging.WARNING, logger="faberon.executor.local"):
        assert executor.get_status(job_id).state == JobState.FAILED
    assert "could not signal process group" in caplog.text
    assert _wait_for_death(child_pid)


def test_cancel_reaches_group(executor: LocalExecutor, tmp_path):
    """A cancel signals the whole group."""
    job_id, child_pid = _submit_orphaning_wrapper(executor, tmp_path)
    executor.cancel(job_id)
    assert executor.get_status(job_id).state == JobState.CANCELLED
    assert _wait_for_death(child_pid)


def test_same_key_returns_same_id(executor: LocalExecutor):
    """A duplicate submission key returns the same job and starts no second process."""
    key = _key()
    first = executor.submit(_request("sleep 0.2", key))
    second = executor.submit(_request("echo other", key))
    assert first == second
    # The duplicate submit did not start a second process: only one runs.
    info = _wait_terminal(executor, first.job_id)
    assert info.state == JobState.COMPLETED


def test_idempotency_survives_restart(executor: LocalExecutor, tmp_path):
    """A new executor on the same state dir dedupes an in-flight submission."""
    key = _key()
    job_id = executor.submit(_request("sleep 0.3", key)).job_id
    restarted = _make_executor(tmp_path / "state")
    assert restarted.submit(_request("sleep 0.3", key)).job_id == job_id
    executor.cancel(job_id)


def test_status_unknown_job(executor: LocalExecutor):
    """Status for an unknown job raises KeyError."""
    with pytest.raises(KeyError):
        executor.get_status("no-such-job")


def test_restart_recovers_running_job(tmp_path):
    """A job started before a restart is still tracked and reapable after."""
    state_dir = tmp_path / "state"
    first = _make_executor(state_dir)
    job_id = first.submit(_request("sleep 0.3", _key())).job_id

    # Simulate a brain restart: a fresh executor on the same dir.
    restarted = _make_executor(state_dir)
    assert restarted.get_status(job_id).state == JobState.RUNNING
    info = _wait_terminal(restarted, job_id)
    assert info.state == JobState.COMPLETED


def test_restart_in_new_process_recovers_running_job(tmp_path):
    """A job submitted by another process stays running until it exits."""
    state_dir, key = tmp_path / "state", _key()
    # Submit from a process that then exits, like a brain before a restart.
    submitter = os.fork()
    if submitter == 0:
        try:
            _make_executor(state_dir).submit(_request("sleep 2", key))
        finally:
            os._exit(0)
    os.waitpid(submitter, 0)

    restarted = _make_executor(state_dir)
    info = restarted.get_status(key)
    assert info.state == JobState.RUNNING
    assert info.exit_code is None
    assert _wait_terminal(restarted, key).state == JobState.COMPLETED


def test_restart_recovers_finished_job(tmp_path):
    """A job finished before a restart still reads its final state after."""
    state_dir = tmp_path / "state"
    first = _make_executor(state_dir)
    job_id = first.submit(_request("true", _key())).job_id
    _wait_terminal(first, job_id)

    restarted = _make_executor(state_dir)
    info = restarted.get_status(job_id)
    assert info.state == JobState.COMPLETED
    assert info.exit_code == 0


@pytest.mark.parametrize(
    "walltime,max_walltime,expected",
    [
        (120, None, 120),  # no cap set: request passes through
        (60, 240, 60),  # under the cap: unchanged
        (240, 120, 120),  # over the cap: clamped
        (120, 120, 120),  # exactly at the cap: unchanged
    ],
)
def test_effective_walltime(walltime, max_walltime, expected, tmp_path):
    """The walltime is clamped to the configured cap, unchanged at or under it."""
    executor = _make_executor(tmp_path / "state", max_walltime=max_walltime)
    request = _request("true", _key(), walltime=walltime)
    assert executor._get_effective_walltime(request) == expected


def test_walltime_clamp_warning(caplog, tmp_path):
    executor = _make_executor(tmp_path / "state", max_walltime=1)
    with caplog.at_level(logging.WARNING, logger="faberon.executor.local"):
        result = executor.submit(_request("true", _key(), walltime=5))
    assert result.walltime == 1
    assert "requested 5 min, clamped to the deployment cap of 1" in caplog.text
