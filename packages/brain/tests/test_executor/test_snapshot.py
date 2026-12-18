"""Unit tests for the per-job repo snapshot (faberon.executor.snapshot).

The snapshot is the job container's view of the experiment: the pinned
commit's tracked tree, never the live repo or its .git.
"""

import subprocess
from pathlib import Path

import pytest

from faberon.executor.snapshot import (
    _get_snapshot_path,
    export_snapshot,
    remove_snapshot,
)

from ..conftest import _git, make_repo


def _head(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD")


def test_export_extracts_the_committed_tree(tmp_path):
    """The snapshot holds the commit's tracked files and no .git."""
    repo = make_repo(tmp_path)
    (repo / "untracked.txt").write_text("not committed\n")
    snap = export_snapshot(repo, _head(repo), "camp:1")

    assert snap == _get_snapshot_path(repo, "camp:1")
    assert (snap / "train.py").read_text() == "baseline\n"
    assert not (snap / ".git").exists()
    # Untracked files do not reach the job.
    assert not (snap / "untracked.txt").exists()
    # The stacked scratch bind needs its destination inside the snapshot.
    assert (snap / ".faberon" / "scratch" / "camp_1").is_dir()


def test_export_reuses_a_complete_snapshot(tmp_path):
    """Same key, same sha: the existing snapshot is kept, not re-extracted."""
    repo = make_repo(tmp_path)
    sha = _head(repo)
    first = export_snapshot(repo, sha, "k")
    (first / "sentinel").write_text("job wrote here\n")

    second = export_snapshot(repo, sha, "k")
    assert second == first
    assert (second / "sentinel").read_text() == "job wrote here\n"


def test_export_failure_leaves_nothing_behind(tmp_path):
    """A bad sha raises; neither the final dir nor a temp sibling survives."""
    repo = make_repo(tmp_path)
    with pytest.raises(RuntimeError, match="git archive failed"):
        export_snapshot(repo, "0" * 40, "k")

    final = _get_snapshot_path(repo, "k")
    assert not final.exists()
    assert list(final.parent.iterdir()) == []


def test_remove_snapshot(tmp_path):
    """Removal deletes the snapshot and is a no-op when it is already gone."""
    repo = make_repo(tmp_path)
    snap = export_snapshot(repo, _head(repo), "k")

    remove_snapshot(repo, "k")
    assert not snap.exists()
    remove_snapshot(repo, "k")  # already gone: no error


def test_export_timeouts(tmp_path, monkeypatch):
    """The archive extract carries a timeout: no wedged submit."""
    repo = make_repo(tmp_path)
    real_run = subprocess.run
    run_kwargs: dict[str, dict] = {}

    def fake_run(args, **kwargs):
        run_kwargs["tar"] = kwargs
        return real_run(args, **kwargs)

    monkeypatch.setattr("faberon.executor.snapshot.subprocess.run", fake_run)
    export_snapshot(repo, _head(repo), "k")

    assert "timeout" in run_kwargs["tar"]
