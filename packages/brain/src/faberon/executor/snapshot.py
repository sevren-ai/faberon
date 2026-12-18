"""Disposable per-job snapshots of the experiment commit.

The job container never mounts the live repo. The snapshot is a ``git archive``
extract of the pinned commit, mounted at the repo's real path.
The live repo and its ``.git`` never enter the
container, so a job cannot plant a git hook that the brain's own commit
would run on the login node.

Dependencies follow the same rule. A repo with a ``uv.lock`` gets its
environment synced into the snapshot's ``.venv`` at export time, on the
login node, where there is network. Mounting or linking the repo's venv
would be poisonable from inside the job; a synced copy dies with the
snapshot.
"""

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from .. import config
from .protocol import _sanitize_job_id

# Network and disk I/O during export must never wedge a submit forever.
_EXTRACT_TIMEOUT_S = 300
_SYNC_TIMEOUT_S = 900


def _sync_dependencies(snapshot: Path) -> None:
    """Install the repo's locked environment into the snapshot's .venv.

    Runs on the login node, with network. ``--locked`` fails loudly on a
    stale lockfile instead of silently syncing old dependencies.
    ``--no-build`` is the host-side guard: wheels install by unpacking and
    only ever run inside the job container, while sdist builds, which would
    execute setup.py here, fail instead. ``--python`` pins the image's
    interpreter so the venv's symlink resolves inside the container.
    ``--link-mode=copy``: otherwise a job's in-place write would poison
    the login node's cache and every venv built from it later.
    ``--no-install-project`` keeps the environment to
    dependencies only: the code is the commit, and a ``[build-system]``
    repo never triggers a build backend here.
    """
    if not (snapshot / "uv.lock").is_file():
        return
    uv = shutil.which("uv")
    if uv is None:
        raise RuntimeError(
            "the repo has a uv.lock but no uv is on PATH on the login node: "
            "install uv so submit can sync the environment"
        )
    try:
        result = subprocess.run(
            [
                uv,
                "sync",
                "--locked",
                "--no-build",
                "--no-install-project",
                "--link-mode=copy",
                "--python",
                config.job_python(),
            ],
            cwd=snapshot,
            capture_output=True,
            text=True,
            timeout=_SYNC_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"uv sync timed out after {_SYNC_TIMEOUT_S}s") from None
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        raise RuntimeError(f"uv sync failed: {detail}")


def _rewrite_shebangs(venv: Path, job_venv: Path) -> None:
    """Point console-script shebangs at the venv's job-visible location."""
    bindir = venv / "bin"
    if not bindir.is_dir():
        return
    old = str(venv).encode()
    new = str(job_venv).encode()
    for script in bindir.iterdir():
        if script.is_symlink() or not script.is_file():
            continue
        with script.open("rb") as f:
            first = f.readline()
        if not first.startswith(b"#!"):
            continue
        data = script.read_bytes()
        if old not in data:
            continue
        script.write_bytes(data.replace(old, new))


def _get_snapshot_path(repo: Path, submission_key: str) -> Path:
    """The job's snapshot directory, on the same filesystem as the repo."""
    return repo / ".faberon" / "snapshots" / _sanitize_job_id(submission_key)


def export_snapshot(repo: Path, sha: str, submission_key: str) -> Path:
    """Extract the pinned commit into the snapshot dir; idempotent.

    Extraction goes to a temp sibling followed by a rename, so a crash never
    leaves a partial snapshot at the final path. An existing final dir is
    complete by construction and is reused: same key, same sha.
    """
    final = _get_snapshot_path(repo, submission_key)
    if final.is_dir():
        return final
    final.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=f".{final.name}-", dir=final.parent))
    try:
        # Stream the archive into tar instead of buffering it in memory
        with subprocess.Popen(
            ["git", "-C", str(repo), "archive", "--format=tar", sha],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as archive:
            try:
                extract = subprocess.run(
                    ["tar", "-x", "-C", str(tmp)],
                    stdin=archive.stdout,
                    timeout=_EXTRACT_TIMEOUT_S,
                )
            except subprocess.TimeoutExpired:
                archive.kill()
                raise RuntimeError(
                    f"tar extract timed out after {_EXTRACT_TIMEOUT_S}s"
                ) from None
            _, archive_err = archive.communicate()
            if archive.returncode != 0:
                detail = archive_err.decode(errors="replace").strip()
                raise RuntimeError(f"git archive failed: {detail}")
            if extract.returncode != 0:
                raise RuntimeError("tar failed to extract the commit archive")
        _sync_dependencies(tmp)
        _rewrite_shebangs(tmp / ".venv", repo / ".venv")
        # The stacked scratch bind needs its destination inside the snapshot.
        target_dir = tmp / ".faberon" / "scratch" / _sanitize_job_id(submission_key)
        target_dir.mkdir(parents=True)
        os.replace(tmp, final)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return final


def remove_snapshot(repo: Path, submission_key: str) -> None:
    """Drop the job's snapshot; the commit can re-create it at any time."""
    shutil.rmtree(_get_snapshot_path(repo, submission_key), ignore_errors=True)
