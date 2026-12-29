"""Experiment tree: commit, tag, and reset operations on the target repo.

One experiment is one commit, tagged ``faberon/<campaign_id>/exp-<N>`` right
after ``commit_file``. Discard is ``reset_hard`` to the parent; the tag
keeps the discarded commit reachable. Assumes sequential checkouts.
"""

import subprocess
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class CommitResult:
    """The experiment commit and its parent."""

    sha: str
    parent_sha: str


def _run(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def get_current_head(repo: Path) -> str:
    """Return the full sha of the current head commit."""
    return _run(repo, "rev-parse", "HEAD")


def has_commits(repo: Path) -> bool:
    """Return whether the repo has at least one commit."""
    result = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", "HEAD"],
        capture_output=True,
        text=True,
    )
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    raise RuntimeError(f"git rev-parse failed: {result.stderr.strip()}")


def get_current_branch(repo: Path) -> str | None:
    """Return the current branch name, or None on a detached HEAD."""
    result = subprocess.run(
        ["git", "-C", str(repo), "symbolic-ref", "-q", "--short", "HEAD"],
        capture_output=True,
        text=True,
    )
    if result.returncode == 1:
        return None
    if result.returncode != 0:
        raise RuntimeError(f"git symbolic-ref failed: {result.stderr.strip()}")
    return result.stdout.strip()


def get_uncommitted_changes(repo: Path) -> list[str]:
    """Return tracked files with uncommited changes"""
    out = _run(repo, "diff", "--name-only", "HEAD", "--")
    return out.splitlines()


def get_untracked_files(repo: Path) -> list[str]:
    """Return untracked files that .gitignore or exclude does not cover."""
    out = _run(repo, "ls-files", "--others", "--exclude-standard")
    return out.splitlines()


def get_tracked_files(repo: Path) -> list[str]:
    """Return every tracked path in the current index."""
    return _run(repo, "ls-files").splitlines()


def get_file_mode(repo: Path, sha: str, path: str) -> str | None:
    """Return a path's Git mode at a commit, or None when it is absent."""
    result = subprocess.run(
        ["git", "-C", str(repo), "ls-tree", sha, "--", path],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(f"git ls-tree failed: {result.stderr.strip()}")
    if not result.stdout.strip():
        return None
    return result.stdout.split(maxsplit=1)[0]


def read_text_at(repo: Path, sha: str, path: str) -> str:
    """Read one file at a commit as UTF-8 text."""
    result = subprocess.run(
        ["git", "-C", str(repo), "show", f"{sha}:{path}"], capture_output=True
    )
    if result.returncode != 0:
        raise ValueError(f"edit policy path {path!r} is not readable at start_sha")
    try:
        return result.stdout.decode()
    except UnicodeDecodeError as e:
        raise ValueError(
            f"edit policy path {path!r} is not a UTF-8 text file"
        ) from e


def is_tracked_file(repo: Path, path: str) -> bool:
    """Return whether path is a tracked file (committed content)."""
    result = subprocess.run(
        ["git", "-C", str(repo), "ls-files", "--error-unmatch", "--", path],
        capture_output=True,
        text=True,
    )
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    raise RuntimeError(f"git ls-files failed: {result.stderr.strip()}")


def branch_exists(repo: Path, name: str) -> bool:
    """Return whether the repo has a local branch with that name."""
    result = subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "rev-parse",
            "--verify",
            "--quiet",
            f"refs/heads/{name}",
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    raise RuntimeError(f"git rev-parse failed: {result.stderr.strip()}")


def get_branch_tip(repo: Path, name: str) -> str:
    """Return the full sha of the branch's tip commit."""
    return _run(repo, "rev-parse", f"refs/heads/{name}")


def create_branch(repo: Path, name: str, sha: str) -> None:
    """Create a branch pointing at the given commit."""
    _run(repo, "branch", name, sha)


def checkout(repo: Path, branch: str) -> None:
    """Switch the working tree to the given branch."""
    _run(repo, "checkout", branch)


def ensure_exclude(repo: Path, entry: str) -> None:
    """Add entry to the repo's local exclude file (.git/info/exclude)."""
    exclude = repo / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    existing = exclude.read_text() if exclude.exists() else ""
    if entry not in existing.splitlines():
        with exclude.open("a") as f:
            f.write(entry + "\n")


def ensure_branch(repo: Path, branch: str) -> None:
    """Raise when the repo is not on the given branch."""
    actual = get_current_branch(repo) or "detached HEAD"
    if actual != branch:
        raise RuntimeError(
            f"repo is on {actual}, not the campaign branch {branch}; refusing to write"
        )


def commit_file(repo: Path, path: str, message: str) -> CommitResult:
    """Commit one file on top of the current head."""
    return commit_files(repo, [path], message)


def commit_files(repo: Path, paths: list[str], message: str) -> CommitResult:
    """Commit only the named files, rejecting every other non-ignored change."""
    allowed = set(paths)
    changed = set(get_uncommitted_changes(repo)) | set(get_untracked_files(repo))
    if unexpected := sorted(changed - allowed):
        raise RuntimeError(
            f"refusing to commit with unrelated changes: {', '.join(unexpected)}"
        )
    parent_sha = get_current_head(repo)
    _run(repo, "add", "--", *paths)
    _run(repo, "commit", "-m", message)
    return CommitResult(sha=get_current_head(repo), parent_sha=parent_sha)


def create_tag(repo: Path, name: str, sha: str) -> None:
    """Tag the given commit with a lightweight tag."""
    _run(repo, "tag", name, sha)


def reset_hard(repo: Path, sha: str) -> None:
    """Move the branch to sha and restore the working tree to match."""
    _run(repo, "reset", "--hard", sha)
