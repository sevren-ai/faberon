"""Unit tests for pure logic in faberon.workflow.runtime (no DBOS, no Postgres)."""

from typing import cast

import pytest

from faberon.executor import JobState
from faberon.ledger import Ledger
from faberon.workflow import Runtime
from faberon.workflow.runtime import _parse_metric, _private_dir

from .._fakes import FakeExecutor


@pytest.mark.parametrize(
    ("stdout", "expected"),
    [
        ("val_bpb: 1.10\nloss: 0.5\n", 1.10),
        ("1.10\n", None),
        ("val_bpb: n/a\n", None),
        ("", None),
    ],
)
def test_parse_metric(stdout: str, expected: float | None) -> None:
    """The metric parses correctly if present."""
    assert _parse_metric(stdout, "val_bpb") == expected


def test_private_dir_is_owner_only(tmp_path) -> None:
    """A new private dir is created owner-only."""
    path = tmp_path / "repo" / ".faberon"
    _private_dir(path)
    assert path.stat().st_mode & 0o777 == 0o700


def test_private_dir_tightens_existing_dir(tmp_path) -> None:
    """An existing dir's permissions are tightened to owner-only."""
    path = tmp_path / ".faberon"
    path.mkdir(mode=0o755)
    _private_dir(path)
    assert path.stat().st_mode & 0o777 == 0o700


def test_cleanup_if_terminal() -> None:
    """Error-path cleanup removes the snapshot when the job is done."""
    executor = FakeExecutor(JobState.COMPLETED)
    runtime = Runtime(executor, cast(Ledger, None), config_name="t")
    runtime._cleanup_if_terminal("fake-1", "/repo", "key-1")
    assert executor.cleaned == ["key-1"]


def test_cleanup_live_jobs() -> None:
    """Error-path cleanup leaves a live job's snapshot alone."""
    executor = FakeExecutor(JobState.RUNNING)
    runtime = Runtime(executor, cast(Ledger, None), config_name="t")
    runtime._cleanup_if_terminal("fake-1", "/repo", "key-1")
    assert executor.cleaned == []


def test_cleanup_no_status() -> None:
    """A failed status check during cleanup is swallowed, not propagated."""

    class _Flaky(FakeExecutor):
        def get_status(self, job_id: str):
            raise RuntimeError("sacct down")

    runtime = Runtime(_Flaky(), cast(Ledger, None), config_name="t")
    runtime._cleanup_if_terminal("fake-1", "/repo", "key-1")  # no exception
