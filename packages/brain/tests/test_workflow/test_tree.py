"""Tests against a throwaway git repo."""

import subprocess
from pathlib import Path

import pytest

from faberon.workflow import tree

from ..conftest import make_repo

_BASELINE_EXPERIMENT = "baseline"


def _git(repo: Path, *args: str) -> str:
    """Separate helper for tests to avoid using the production private copy"""
    result = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _get_head(repo: Path) -> str:
    return tree.get_current_head(repo)


def test_commit_file(tmp_path: Path) -> None:
    """commit_file commits the target and returns the new and parent shas."""
    repo = make_repo(tmp_path, _BASELINE_EXPERIMENT)
    baseline_sha = _get_head(repo)
    train_loc = repo / "train.py"
    train_loc.write_text("experiment A\n")
    result = tree.commit_file(repo, "train.py", "A fine experiment")
    assert result.sha == _get_head(repo)
    assert result.parent_sha == baseline_sha
    assert result.sha != baseline_sha


def test_commit_file_errors(tmp_path: Path) -> None:
    """Committing without changes or a missing file raises."""
    repo = make_repo(tmp_path, _BASELINE_EXPERIMENT)
    with pytest.raises(RuntimeError):
        tree.commit_file(repo, "train.py", "no change")

    with pytest.raises(RuntimeError):
        tree.commit_file(repo, "missing.py", "super interesting missing file")


def test_commit_files(tmp_path: Path) -> None:
    """One commit contains all and only the returned file replacements."""
    repo = make_repo(tmp_path, _BASELINE_EXPERIMENT)
    (repo / "config.py").write_text("VALUE = 1\n")
    _git(repo, "add", "config.py")
    _git(repo, "commit", "-m", "add config")
    (repo / "train.py").write_text("experiment A\n")
    (repo / "config.py").write_text("VALUE = 2\n")

    result = tree.commit_files(
        repo, ["train.py", "config.py"], "A multi-file experiment"
    )

    assert result.sha == _get_head(repo)
    changed = _git(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD")
    assert changed.splitlines() == ["config.py", "train.py"]


def test_commit_files_rejects_unrelated_changes(tmp_path: Path) -> None:
    """A scoped commit refuses changes outside the returned paths."""
    repo = make_repo(tmp_path, _BASELINE_EXPERIMENT)
    head = _get_head(repo)
    (repo / "train.py").write_text("experiment A\n")
    (repo / "notes.txt").write_text("unrelated\n")

    with pytest.raises(RuntimeError, match="unrelated changes: notes.txt"):
        tree.commit_files(repo, ["train.py"], "A scoped experiment")
    assert _get_head(repo) == head


def test_is_tracked_file(tmp_path: Path) -> None:
    """Tracked files are committed content; untracked and ignored ones are not."""
    repo = make_repo(tmp_path, _BASELINE_EXPERIMENT)
    assert tree.is_tracked_file(repo, "train.py")

    (repo / "notes.txt").write_text("scratch\n")
    assert not tree.is_tracked_file(repo, "notes.txt")

    (repo / ".gitignore").write_text("notes.txt\n")
    assert not tree.is_tracked_file(repo, "notes.txt")


def test_discard(tmp_path: Path) -> None:
    """reset_hard moves HEAD back and restores the baseline content."""
    repo = make_repo(tmp_path, _BASELINE_EXPERIMENT)
    train_loc = repo / "train.py"
    train_loc.write_text("experiment S\n")
    result = tree.commit_file(repo, "train.py", "Some experiment")
    assert _BASELINE_EXPERIMENT not in train_loc.read_text()

    tree.reset_hard(repo, result.parent_sha)
    assert _get_head(repo) == result.parent_sha
    assert _BASELINE_EXPERIMENT in train_loc.read_text()


def test_keep_continue(tmp_path: Path) -> None:
    """After a keep, the next experiment builds on the kept commit."""
    repo = make_repo(tmp_path, _BASELINE_EXPERIMENT)
    train_loc = repo / "train.py"
    train_loc.write_text("experiment 1\n")
    kept = tree.commit_file(repo, "train.py", "My first experiment")

    train_loc.write_text("experiment 2\n")
    second = tree.commit_file(repo, "train.py", "My second experiment")

    assert second.parent_sha == kept.sha


def test_discard_continue(tmp_path: Path) -> None:
    """After a discard, the next experiment builds on the baseline commit."""
    repo = make_repo(tmp_path, _BASELINE_EXPERIMENT)
    baseline_sha = _get_head(repo)
    train_loc = repo / "train.py"
    train_loc.write_text("experiment 1\n")
    discarded = tree.commit_file(repo, "train.py", "My first experiment")
    tree.reset_hard(repo, discarded.parent_sha)

    train_loc.write_text("experiment 2\n")
    second = tree.commit_file(repo, "train.py", "My second experiment")

    assert second.parent_sha == baseline_sha
    assert discarded.sha not in _git(repo, "log", "--format=%H")
    # The dangling commit is still recoverable by sha
    assert _git(repo, "cat-file", "-t", discarded.sha) == "commit"


def test_create_tag(tmp_path: Path) -> None:
    """create_tag points the tag at the commit without moving HEAD."""
    repo = make_repo(tmp_path, _BASELINE_EXPERIMENT)
    head = _get_head(repo)
    tree.create_tag(repo, "faberon/some-campaign/exp-1", head)
    assert _git(repo, "rev-parse", "faberon/some-campaign/exp-1") == head
    # Creating a tag does not move HEAD.
    assert _get_head(repo) == head


def test_tagged_discard_stays_reachable(tmp_path: Path) -> None:
    """A tagged discard leaves the branch but stays reachable through the tag."""
    repo = make_repo(tmp_path, _BASELINE_EXPERIMENT)
    train_loc = repo / "train.py"
    train_loc.write_text("experiment 1\n")
    discarded = tree.commit_file(repo, "train.py", "My first experiment")
    tree.create_tag(repo, "faberon/some-campaign/exp-1", discarded.sha)

    tree.reset_hard(repo, discarded.parent_sha)

    assert discarded.sha not in _git(repo, "log", "--format=%H")
    assert _git(repo, "rev-parse", "faberon/some-campaign/exp-1") == discarded.sha


def test_discard_uncommitted_changes(tmp_path: Path) -> None:
    """reset_hard clears uncommitted changes to the target file."""
    repo = make_repo(tmp_path, _BASELINE_EXPERIMENT)
    train_loc = repo / "train.py"
    train_loc.write_text("experiment 1\n")
    result = tree.commit_file(repo, "train.py", "My first experiment")
    train_loc.write_text("uncommitted mess\n")

    assert _BASELINE_EXPERIMENT not in train_loc.read_text()
    tree.reset_hard(repo, result.parent_sha)
    assert _BASELINE_EXPERIMENT in train_loc.read_text()


def test_uncommitted_changes(tmp_path: Path) -> None:
    """Uncommited changes are checked only in tracked files"""
    repo = make_repo(tmp_path, _BASELINE_EXPERIMENT)
    assert tree.get_uncommitted_changes(repo) == []

    # Untracked files are not included in this check.
    (repo / "notes.txt").write_text("scratch\n")
    assert tree.get_uncommitted_changes(repo) == []

    # Modified and staged tracked files do.
    (repo / "train.py").write_text("work in progress\n")
    assert tree.get_uncommitted_changes(repo) == ["train.py"]
    _git(repo, "add", "train.py")
    assert tree.get_uncommitted_changes(repo) == ["train.py"]


def test_untracked_files(tmp_path: Path) -> None:
    """Untracked files are listed unless git exclude rules cover them."""
    repo = make_repo(tmp_path, _BASELINE_EXPERIMENT)
    assert tree.get_untracked_files(repo) == []

    (repo / "helpers.py").write_text("x = 1\n")
    assert tree.get_untracked_files(repo) == ["helpers.py"]

    # Ignored files do not count.
    (repo / ".gitignore").write_text("helpers.py\noutputs/\n")
    (repo / "outputs").mkdir()
    (repo / "outputs" / "log.txt").write_text("run output\n")
    assert tree.get_untracked_files(repo) == [".gitignore"]
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-m", "ignore rules")
    assert tree.get_untracked_files(repo) == []


def test_has_commits(tmp_path: Path) -> None:
    """has_commits is False for an empty repo and an error outside any repo."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    assert not tree.has_commits(repo)

    _git(repo, "config", "user.email", "smith@forge.com")
    _git(repo, "config", "user.name", "Black")
    (repo / "train.py").write_text("baseline\n")
    _git(repo, "add", "train.py")
    _git(repo, "commit", "-m", "baseline")
    assert tree.has_commits(repo)

    # Not a repo at all is an error, not an empty repo.
    with pytest.raises(RuntimeError):
        tree.has_commits(tmp_path)


def test_branch_helpers(tmp_path: Path) -> None:
    """Test git helpers: exists, tip, create, checkout."""
    repo = make_repo(tmp_path, _BASELINE_EXPERIMENT)
    head = _get_head(repo)
    assert tree.branch_exists(repo, "main")
    assert not tree.branch_exists(repo, "work")
    assert tree.get_branch_tip(repo, "main") == head

    tree.create_branch(repo, "work", head)
    assert tree.branch_exists(repo, "work")
    assert tree.get_branch_tip(repo, "work") == head
    # Creating a branch does not move HEAD.
    assert tree.get_current_branch(repo) == "main"

    tree.checkout(repo, "work")
    assert tree.get_current_branch(repo) == "work"
    tree.checkout(repo, "main")
    assert tree.get_current_branch(repo) == "main"


def test_ensure_exclude(tmp_path: Path) -> None:
    """ensure_exclude adds the pattern to .git/info/exclude exactly once."""
    repo = make_repo(tmp_path, _BASELINE_EXPERIMENT)
    tree.ensure_exclude(repo, ".faberon/")
    exclude = repo / ".git" / "info" / "exclude"
    assert ".faberon/" in exclude.read_text().splitlines()

    # Idempotent: no duplicate entry.
    tree.ensure_exclude(repo, ".faberon/")
    assert exclude.read_text().splitlines().count(".faberon/") == 1


def test_ensure_branch(tmp_path: Path) -> None:
    """ensure_branch passes on the campaign branch and fails off it or detached."""
    repo = make_repo(tmp_path, _BASELINE_EXPERIMENT)
    tree.ensure_branch(repo, "main")

    _git(repo, "checkout", "-b", "other")
    with pytest.raises(RuntimeError, match="not the campaign branch main"):
        tree.ensure_branch(repo, "main")
    tree.ensure_branch(repo, "other")

    _git(repo, "checkout", "--detach", "HEAD")
    with pytest.raises(RuntimeError, match="detached HEAD"):
        tree.ensure_branch(repo, "main")
