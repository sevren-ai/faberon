"""Tests for experiment file reading, validation, and writing."""

from pathlib import Path

import pytest

from faberon.schema import EditPolicy
from faberon.workflow.edits import (
    read_tracked_file,
    validate_replacements,
    write_replacements,
)

from ..conftest import _git, make_repo


def _track(repo: Path, path: str, content: str) -> None:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content)
    _git(repo, "add", path)
    _git(repo, "commit", "-m", f"add {path}")


def test_write_multiple_files(tmp_path: Path) -> None:
    """An only policy accepts replacements for all of its allowed files."""
    repo = make_repo(tmp_path)
    _track(repo, "config.py", "VALUE = 1\n")
    policy = EditPolicy(mode="only", paths=["train.py", "config.py"])

    write_replacements(
        repo,
        policy,
        {"train.py": "print('new')\n", "config.py": "VALUE = 2\n"},
    )

    assert (repo / "train.py").read_text() == "print('new')\n"
    assert (repo / "config.py").read_text() == "VALUE = 2\n"


def test_all_except_denied_file(tmp_path: Path) -> None:
    """A denylisted file cannot be replaced under all_except."""
    repo = make_repo(tmp_path)
    policy = EditPolicy(mode="all_except", paths=["train.py"])

    with pytest.raises(ValueError, match="not allowed"):
        validate_replacements(repo, policy, {"train.py": "print('new')\n"})
    assert read_tracked_file(repo, "train.py") == "baseline\n"


def test_new_file(tmp_path: Path) -> None:
    """Only all_except with allow_new_files permits a new file."""
    repo = make_repo(tmp_path)
    denied = EditPolicy(mode="all_except", paths=[])
    with pytest.raises(ValueError, match="not allowed"):
        validate_replacements(repo, denied, {"helpers.py": "VALUE = 1\n"})

    allowed = EditPolicy(mode="all_except", paths=[], allow_new_files=True)
    write_replacements(repo, allowed, {"src/helpers.py": "VALUE = 1\n"})
    assert (repo / "src/helpers.py").read_text() == "VALUE = 1\n"


def test_new_file_shadow(tmp_path: Path) -> None:
    """A new same-named file cannot shadow a tracked module."""
    repo = make_repo(tmp_path)
    policy = EditPolicy(mode="all_except", paths=[], allow_new_files=True)

    with pytest.raises(ValueError, match="shadow"):
        validate_replacements(repo, policy, {"src/train.py": "print('bad')\n"})


def test_rejected_replacements(tmp_path: Path) -> None:
    """Replacements must change an existing UTF-8 text file."""
    repo = make_repo(tmp_path)
    policy = EditPolicy(mode="only", paths=["train.py"])
    with pytest.raises(ValueError, match="identical"):
        validate_replacements(repo, policy, {"train.py": "baseline\n"})

    (repo / "model.bin").write_bytes(b"\x89PNG\r\n\x1a\n\x00")
    _git(repo, "add", "model.bin")
    _git(repo, "commit", "-m", "add binary")
    binary_policy = EditPolicy(mode="only", paths=["model.bin"])
    with pytest.raises(ValueError, match="UTF-8"):
        validate_replacements(repo, binary_policy, {"model.bin": "text\n"})


def test_symlink(tmp_path: Path) -> None:
    """A tracked symlink is not an editable regular file."""
    repo = make_repo(tmp_path)
    (repo / "link.py").symlink_to("train.py")
    _git(repo, "add", "link.py")
    _git(repo, "commit", "-m", "add link")
    policy = EditPolicy(mode="only", paths=["link.py"])

    with pytest.raises(ValueError, match="symlink"):
        validate_replacements(repo, policy, {"link.py": "print('new')\n"})
