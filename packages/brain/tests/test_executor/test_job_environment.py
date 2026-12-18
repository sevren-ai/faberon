"""Job-environment test: run the rendered batch script as the job sees it.

Composes the pieces the Slurm executor wires together (the snapshot export
from executor.snapshot, the script render from executor.slurm) and runs the
result under job conditions: no HOME (the container never mounts it), the
snapshot as working directory, and the network dropped where unshare
permits. This catches job-environment regressions (cache, script
resolution) without a cluster; only pyxis, enroot, and Slurm itself stay
cluster-only.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from faberon.executor.slurm import _render_script
from faberon.executor.snapshot import export_snapshot

from ..conftest import _git, make_repo

_PYPROJECT = (
    '[project]\nname = "exp"\nversion = "0.1.0"\nrequires-python = ">=3.10"\n'
    'dependencies = ["packaging>=23"]\n'
)


def _has_network_namespace() -> bool:
    result = subprocess.run(["unshare", "-n", "true"], capture_output=True)
    return result.returncode == 0


def test_uv_plan_command_runs_in_the_job_environment(tmp_path):
    """`uv run --frozen train.py` imports its locked dependency in the job env."""
    if shutil.which("uv") is None or not Path("/usr/bin/python3").exists():
        pytest.skip("the dependency sync needs uv and /usr/bin/python3")
    repo = make_repo(tmp_path)
    (repo / "pyproject.toml").write_text(_PYPROJECT)
    (repo / "train.py").write_text(
        "from packaging.version import Version\n"
        'assert Version("1.10") > Version("1.9"), "dependency not importable"\n'
        'print("val_bpb: 1.10")\n'
    )
    subprocess.run(["uv", "lock"], cwd=repo, check=True, capture_output=True)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "deps")
    sha = _git(repo, "rev-parse", "HEAD")

    # The same steps SlurmExecutor.submit takes: snapshot with synced venv,
    # scratch dir, rendered script. The snapshot stands in for the repo mount.
    key = "job-env"
    snapshot = export_snapshot(repo, sha, key)
    scratch = repo / ".faberon" / "scratch" / key
    scratch.mkdir(parents=True)
    script = _render_script(
        ["uv", "run", "--frozen", "train.py"],
        drop_network=True,
        uv_cache_dir=str(scratch / ".uv-cache"),
    )
    if not _has_network_namespace():
        # The network drop is unit-tested separately; it is not what this
        # test protects.
        script = script.replace("exec unshare -n ", "exec ")

    job = subprocess.run(
        ["sh", "-c", script],
        cwd=snapshot,
        env={**os.environ, "HOME": "/nonexistent"},
        capture_output=True,
        text=True,
    )
    assert job.returncode == 0, job.stderr
    assert "val_bpb: 1.10" in job.stdout
