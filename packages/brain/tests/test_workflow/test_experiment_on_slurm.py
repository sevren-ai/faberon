"""Test running an experiment as a Slurm job.

Skipped unless Postgres is reachable, ``slurm_account`` is in the config
file, and ``FABERON_SLURM_INTEGRATION=1`` is set. Run on the login node:

    FABERON_SLURM_INTEGRATION=1 uv run pytest -m slurm

This verifies the real ``SlurmExecutor`` path: sbatch submission, sacct poll
to completion, metric parse, judgment, and ledger recording.
"""

import os
import shutil
import subprocess
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from dbos import DBOS, DBOSConfig

from faberon import config as faberon_config
from faberon.executor.slurm import SlurmExecutor
from faberon.ledger import Ledger
from faberon.schema import Command, EventType
from faberon.workflow import ExperimentSetup, Runtime

from ..conftest import _git

pytestmark = [pytest.mark.postgres, pytest.mark.slurm]


def _init_repo(repo: Path) -> str:
    """Commit the repo's current contents and return HEAD.

    The executor snapshots the request's sha with git archive, so the test
    repo must be a real git repo and the setup's sha must be real.
    """
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def dbos() -> Iterator[None]:
    DBOS.destroy()
    db_url = faberon_config.database_url()
    config: DBOSConfig = {
        "name": "faberon-slurm-test",
        "system_database_url": db_url,
        "application_database_url": db_url,
        "run_admin_server": False,
        "log_level": "WARNING",
    }
    DBOS(config=config)
    DBOS.reset_system_database(truncate=True)
    connection = Ledger(db_url)._conn
    connection.execute("TRUNCATE events RESTART IDENTITY")
    yield
    DBOS.destroy()


@pytest.fixture(scope="module")
def cuda_image() -> str:
    """A CUDA-capable deployment image (nvcc present) on the shared fs."""
    override = os.environ.get("FABERON_TEST_CUDA_IMAGE")
    image = (
        Path(override).expanduser()
        if override
        else Path(faberon_config.container_image()).expanduser()
    )
    if not image.is_file():
        pytest.skip(
            f"no CUDA image at {image}: build it with `faberon image build "
            "--containerfile Containerfile.python-cuda`"
        )
    if not shutil.which("enroot"):
        pytest.skip("no enroot on the login node")
    name = f"cuda-probe-{uuid.uuid4().hex[:8]}"
    env = {**os.environ, "NVIDIA_VISIBLE_DEVICES": "void"}
    env["PATH"] = f"{Path.home()}/.local/bin:{env['PATH']}"
    create = subprocess.run(
        ["enroot", "create", "-n", name, str(image)],
        capture_output=True,
        text=True,
        env=env,
    )
    if create.returncode != 0:
        pytest.skip(f"cannot extract {image}: {create.stderr.strip()}")
    try:
        probe = subprocess.run(
            ["enroot", "start", "--root", name, "nvcc", "--version"],
            capture_output=True,
            text=True,
            env=env,
        )
    finally:
        subprocess.run(["enroot", "remove", "-f", name], capture_output=True, env=env)
    if probe.returncode != 0:
        pytest.skip(
            f"no nvcc in {image}: build the CUDA variant with `faberon image "
            "build --containerfile Containerfile.python-cuda`"
        )
    return str(image)


@pytest.mark.cuda
def test_cuda_experiment_on_slurm(dbos, tmp_path, cuda_image):
    """nvcc and torch.compile both build and run code inside the CUDA image."""
    (tmp_path / "t.cu").write_text(
        "__global__ void k() {}\n"
        "int main() { k<<<1,1>>>(); cudaDeviceSynchronize();"
        " return (int)cudaGetLastError(); }\n"
    )
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "cuda-test"\nversion = "0.1.0"\n'
        'requires-python = ">=3.10"\ndependencies = ["torch==2.9.1"]\n\n'
        '[tool.uv.sources]\ntorch = [{ index = "pytorch-cu128" }]\n\n'
        '[[tool.uv.index]]\nname = "pytorch-cu128"\n'
        'url = "https://download.pytorch.org/whl/cu128"\nexplicit = true\n'
    )
    (tmp_path / "train.py").write_text(
        "import torch\n"
        "@torch.compile\n"
        "def square(x):\n"
        "    return x * x\n"
        'assert square(torch.ones(1, device="cuda")).item() == 1\n'
        'print("val_bpb: 1.0")\n'
    )
    subprocess.run(["uv", "lock"], cwd=tmp_path, check=True, capture_output=True)
    sha = _init_repo(tmp_path)
    # -arch=native targets the GPU on the node that runs the job (H100).
    # Both outputs stay in the disposable snapshot.
    command = Command(
        program="sh",
        args=[
            "-c",
            f"nvcc -arch=native {tmp_path}/t.cu -o t && ./t && "
            "uv run --frozen train.py",
        ],
    )
    submission_key = f"cuda-{uuid.uuid4().hex}"
    account = faberon_config.slurm_account()
    assert account is not None
    executor = SlurmExecutor(
        account=account,
        container_image=cuda_image,
        max_walltime=10,
    )
    ledger = Ledger(faberon_config.database_url())
    runtime = Runtime(executor, ledger, config_name=f"cuda-{uuid.uuid4().hex}")
    DBOS.register_instance(runtime)
    DBOS.launch()

    campaign_id = uuid.uuid4()
    judgment = runtime.run_experiment(
        ExperimentSetup(
            campaign_id=campaign_id,
            command=command,
            submission_key=submission_key,
            metric="val_bpb",
            repo_path=str(tmp_path),
            baseline=1.23,
            poll_interval_seconds=5.0,
            walltime=10,
            index=1,
            sha=sha,
            gpus=1,
        )
    )
    log = tmp_path / ".faberon" / f"{submission_key}.out"
    log_text = log.read_text(errors="replace") if log.exists() else "<missing>"
    assert judgment.judgment == "keep", (
        f"result={judgment}\njob log ({log}):\n{log_text}"
    )

    events = list(ledger.tail(campaign_id))
    ledger.close()
    types = [e.type for e in events]
    assert types == [
        EventType.EXPERIMENT_SUBMITTED,
        EventType.EXPERIMENT_COMPLETED,
        EventType.EXPERIMENT_JUDGED,
    ]


def test_uv_run_slurm(dbos, tmp_path, container_image, monkeypatch):
    """The exact plan command for a uv project: `uv run --frozen train.py`.

    The job uses its locked dependencies and mounted host-relative cache with
    no network and no home mount. .python-version cannot trigger a download.
    """
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "exp"\nversion = "0.1.0"\nrequires-python = ">=3.10"\n'
        'dependencies = ["packaging>=23"]\n'
    )
    (tmp_path / ".python-version").write_text("3.10\n")
    (tmp_path / "train.py").write_text(
        "from pathlib import Path\n"
        "from packaging.version import Version\n"
        'cache = Path.home() / ".cache/autoresearch/tokenizer/tokenizer.pkl"\n'
        'assert cache.read_text() == "ok\\n", "mounted cache not found"\n'
        'assert Version("1.10") > Version("1.9"), "dependency not importable"\n'
        'print("val_bpb: 1.10")\n'
    )
    subprocess.run(["uv", "lock"], cwd=tmp_path, check=True, capture_output=True)
    sha = _init_repo(tmp_path)
    home = tmp_path.parent / f"{tmp_path.name}-home"
    cache = home / ".cache" / "autoresearch" / "tokenizer"
    cache.mkdir(parents=True)
    (cache / "tokenizer.pkl").write_text("ok\n")
    monkeypatch.setenv("HOME", str(home))
    command = Command(program="uv", args=["run", "--frozen", "train.py"])
    submission_key = f"uv-{uuid.uuid4().hex}"
    account = faberon_config.slurm_account()
    assert account is not None
    executor = SlurmExecutor(
        account=account,
        container_image=container_image,
        max_walltime=10,
    )
    ledger = Ledger(faberon_config.database_url())
    runtime = Runtime(executor, ledger, config_name=f"uv-{uuid.uuid4().hex}")
    DBOS.register_instance(runtime)
    DBOS.launch()

    judgment = runtime.run_experiment(
        ExperimentSetup(
            campaign_id=uuid.uuid4(),
            command=command,
            submission_key=submission_key,
            metric="val_bpb",
            repo_path=str(tmp_path),
            baseline=1.23,
            poll_interval_seconds=5.0,
            walltime=10,
            index=1,
            sha=sha,
            readonly_mounts=[str(home / ".cache" / "autoresearch")],
        )
    )
    log = tmp_path / ".faberon" / f"{submission_key}.out"
    log_text = log.read_text(errors="replace") if log.exists() else "<missing>"
    assert judgment.judgment == "keep", (
        f"result={judgment}\njob log ({log}):\n{log_text}"
    )


def test_experiment_on_slurm(dbos, tmp_path, container_image):
    """One experiment runs on Slurm end to end: submit, poll, parse, judge, record."""
    # The job prints the metric to stdout, which lands in the job log at
    # {repo}/.faberon/{submission_key}.out; the workflow parses it from there.
    (tmp_path / "train.py").write_text("print('val_bpb: 1.10')\n")
    sha = _init_repo(tmp_path)
    command = Command(program="python3", args=["train.py"])
    submission_key = f"slurm-{uuid.uuid4().hex}"
    account = faberon_config.slurm_account()
    assert account is not None
    executor = SlurmExecutor(
        account=account,
        container_image=container_image,
        max_walltime=10,
    )
    ledger = Ledger(faberon_config.database_url())
    runtime = Runtime(executor, ledger, config_name=f"slurm-{uuid.uuid4().hex}")
    DBOS.register_instance(runtime)
    DBOS.launch()

    campaign_id = uuid.UUID("00000000-0342-0342-0342-000000000000")
    judgment = runtime.run_experiment(
        ExperimentSetup(
            campaign_id=campaign_id,
            command=command,
            submission_key=submission_key,
            metric="val_bpb",
            repo_path=str(tmp_path),
            baseline=1.23,
            poll_interval_seconds=5.0,
            walltime=10,
            index=1,
            sha=sha,
            gpus=0,
        )
    )
    log = tmp_path / ".faberon" / f"{submission_key}.out"
    log_text = log.read_text(errors="replace") if log.exists() else "<missing>"
    assert judgment.judgment == "keep", (
        f"result={judgment}\njob log ({log}):\n{log_text}"
    )

    events = list(ledger.tail(campaign_id))
    ledger.close()
    types = [e.type for e in events]
    assert types == [
        EventType.EXPERIMENT_SUBMITTED,
        EventType.EXPERIMENT_COMPLETED,
        EventType.EXPERIMENT_JUDGED,
    ]
