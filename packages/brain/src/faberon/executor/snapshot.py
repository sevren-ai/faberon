"""Disposable per-job snapshots of the experiment commit.

The job container never mounts the live repo. The snapshot is a ``git archive``
extract of the pinned commit, mounted at the repo's real path.
The live repo and its ``.git`` never enter the
container, so a job cannot plant a git hook that the brain's own commit
would run on the login node.
"""

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from .protocol import _sanitize_job_id


def snapshot_path(repo: Path, submission_key: str) -> Path:
    """The job's snapshot directory, on the same filesystem as the repo."""
    return repo / ".faberon" / "snapshots" / _sanitize_job_id(submission_key)


def export_snapshot(repo: Path, sha: str, submission_key: str) -> Path:
    """Extract the pinned commit into the snapshot dir; idempotent.

    Extraction goes to a temp sibling followed by a rename, so a crash never
    leaves a partial snapshot at the final path. An existing final dir is
    complete by construction and is reused: same key, same sha.
    """
    final = snapshot_path(repo, submission_key)
    if final.is_dir():
        return final
    final.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=f".{final.name}-", dir=final.parent))
    try:
        archive = subprocess.run(
            ["git", "-C", str(repo), "archive", "--format=tar", sha],
            capture_output=True,
        )
        if archive.returncode != 0:
            detail = archive.stderr.decode(errors="replace").strip()
            raise RuntimeError(f"git archive failed: {detail}")
        extract = subprocess.run(["tar", "-x", "-C", str(tmp)], input=archive.stdout)
        if extract.returncode != 0:
            raise RuntimeError("tar failed to extract the commit archive")
        # The stacked scratch bind needs its destination inside the snapshot.
        (tmp / ".faberon" / "scratch" / _sanitize_job_id(submission_key)).mkdir(
            parents=True
        )
        os.replace(tmp, final)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return final


def remove_snapshot(repo: Path, submission_key: str) -> None:
    """Drop the job's snapshot; the commit can re-create it at any time."""
    shutil.rmtree(snapshot_path(repo, submission_key), ignore_errors=True)
