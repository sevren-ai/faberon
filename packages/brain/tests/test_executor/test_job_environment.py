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

_PACKAGED_PYPROJECT = (
    '[project]\nname = "tlib"\nversion = "0.1.0"\nrequires-python = ">=3.10"\n'
    'dependencies = ["packaging>=23"]\n\n'
    '[build-system]\nrequires = ["setuptools"]\n'
    'build-backend = "setuptools.build_meta"\n\n'
    '[tool.setuptools]\npackages = ["tlib"]\n'
)


def _has_network_namespace() -> bool:
    result = subprocess.run(["unshare", "-n", "true"], capture_output=True)
    return result.returncode == 0


def _run_in_job_env(
    repo: Path, key: str, argv: list[str]
) -> subprocess.CompletedProcess:
    """Run argv through the rendered script as the job environment would.

    The same steps SlurmExecutor.submit takes: snapshot with synced venv,
    scratch dir, rendered script. The snapshot stands in for the repo mount.
    """
    snapshot = export_snapshot(repo, _git(repo, "rev-parse", "HEAD"), key)
    if (snapshot / "uv.lock").is_file():
        # The production sync runs inside the job image (sync_in_image);
        # the harness syncs on the host with the same flags.
        subprocess.run(
            [
                "uv",
                "sync",
                "--locked",
                "--no-build",
                "--no-install-project",
                "--link-mode=copy",
                "--python",
                "/usr/bin/python3",
            ],
            cwd=snapshot,
            check=True,
            capture_output=True,
        )
    scratch = repo / ".faberon" / "scratch" / key
    scratch.mkdir(parents=True)
    script = _render_script(
        argv,
        drop_network=True,
        uv_cache_dir=str(scratch / ".uv-cache"),
        uv_python="/usr/bin/python3",
    )
    if not _has_network_namespace():
        # The network drop is unit-tested separately; it is not what these
        # tests protect.
        script = script.replace("exec unshare -n ", "exec ")
    return subprocess.run(
        ["sh", "-c", script],
        cwd=snapshot,
        env={**os.environ, "HOME": "/nonexistent"},
        capture_output=True,
        text=True,
    )


def test_uv_plan_command_runs_in_the_job_environment(tmp_path):
    """A .python-version file cannot trigger an interpreter download."""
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
    (repo / ".python-version").write_text("3.99\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "deps")

    job = _run_in_job_env(repo, "job-env", ["uv", "run", "--frozen", "train.py"])
    assert job.returncode == 0, job.stderr
    assert "val_bpb: 1.10" in job.stdout


def test_uv_plan_command_packaged_repo(tmp_path):
    """A [build-system] repo syncs deps-only; the job runs `uv run --no-sync`."""
    if shutil.which("uv") is None or not Path("/usr/bin/python3").exists():
        pytest.skip("the dependency sync needs uv and /usr/bin/python3")
    repo = make_repo(tmp_path)
    (repo / "pyproject.toml").write_text(_PACKAGED_PYPROJECT)
    (repo / "tlib").mkdir()
    (repo / "tlib" / "__init__.py").write_text("X = 1\n")
    (repo / "train.py").write_text(
        "import tlib\n"
        "from packaging.version import Version\n"
        'assert tlib.X == 1 and Version("1.10") > Version("1.9")\n'
        'print("val_bpb: 1.10")\n'
    )
    subprocess.run(["uv", "lock"], cwd=repo, check=True, capture_output=True)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "deps")

    job = _run_in_job_env(repo, "job-env", ["uv", "run", "--no-sync", "train.py"])
    assert job.returncode == 0, job.stderr
    assert "val_bpb: 1.10" in job.stdout
