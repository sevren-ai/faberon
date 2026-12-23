"""Unit tests for the pure logic of faberon.executor.slurm.

These test module-level functions (script rendering, sbatch command
construction, sacct parsing, Slurm-state to JobState mapping) plus one
submit-level test for the working directory and the job environment. The
rest of the subprocess orchestration is verified on-cluster by
test_slurm_integration.py.
"""

import logging
import subprocess

import pytest

from faberon import config
from faberon.executor import JobState
from faberon.executor.protocol import JobInfo, SubmitRequest
from faberon.executor.slurm import (
    ContainerSpec,
    SlurmExecutor,
    _map_state,
    _parse_exit_code,
    _parse_sacct_line,
    _render_container_args,
    _render_sbatch,
    _render_script,
)
from faberon.executor.snapshot import export_snapshot

from ..conftest import _git, make_repo


@pytest.fixture
def image(tmp_path) -> str:
    """A stand-in container image: the executor only checks it exists."""
    path = tmp_path / "image.sqsh"
    path.touch()
    return str(path)


def test_container_image_exist(tmp_path):
    """Construction refuses a missing image: jobs always run in a container."""
    with pytest.raises(ValueError, match="does not exist"):
        SlurmExecutor("minerva", container_image=str(tmp_path / "missing.sqsh"))


def test_render_script_drop_network():
    """A drop_network script drops the network before exec'ing the command."""
    script = _render_script(["python", "train.py", "--x=1 2"], drop_network=True)
    assert script == "#!/bin/sh\nset -eu\nexec unshare -n python train.py '--x=1 2'\n"


def test_render_script_uv_cache():
    """Offline jobs get host-relative caches and the sync interpreter."""
    script = _render_script(
        ["uv", "run", "train.py"],
        drop_network=True,
        home="/home/test user",
        uv_cache_dir="/s/k1/.uv-cache",
        uv_python="/usr/bin/python3",
    )
    assert script == (
        "#!/bin/sh\nset -eu\n"
        "export HOME='/home/test user'\n"
        "export UV_CACHE_DIR=/s/k1/.uv-cache\n"
        "export UV_PYTHON=/usr/bin/python3\n"
        "export UV_PYTHON_DOWNLOADS=never\n"
        "exec unshare -n uv run train.py\n"
    )


def test_render_script_cwd():
    """Container scripts enter the mounted repo before running the command."""
    script = _render_script(
        ["python", "train.py"],
        drop_network=True,
        uv_cache_dir="/s/k1/.uv-cache",
        cwd="/repo with space",
    )
    assert script == (
        "#!/bin/sh\nset -eu\n"
        "export UV_CACHE_DIR=/s/k1/.uv-cache\n"
        "cd '/repo with space'\n"
        "exec unshare -n python train.py\n"
    )


def test_render_container_args():
    """The pyxis flags are all rendered correctly."""
    spec = ContainerSpec(
        image="/img/f.sqsh",
        repo="/home/u/repo",
        repo_source="/home/u/repo/.faberon/snapshots/k1",
        scratch="/home/u/repo/.faberon/scratch/k1",
    )
    assert _render_container_args(spec, gpus=2) == [
        "--container-image=/img/f.sqsh",
        "--no-container-mount-home",
        # The snapshot mounts writable at the repo's real path: a disposable
        # copy, so writes and remounts can never reach the live repo.
        "--container-mounts=/home/u/repo/.faberon/snapshots/k1:/home/u/repo,"
        "/home/u/repo/.faberon/scratch/k1:/home/u/repo/.faberon/scratch/k1",
        "--container-remap-root",
        "--container-env=NVIDIA_VISIBLE_DEVICES",
    ]


def test_render_readonly_mounts():
    """Data mounts sit between the repo and the scratch mount, all read-only."""
    spec = ContainerSpec(
        image="/i",
        repo="/r",
        repo_source="/snap/k1",
        scratch="/s/k1",
        readonly_mounts=("/data/imagenet", "/data/weights"),
    )
    args = _render_container_args(spec, gpus=1)
    assert args[2] == (
        "--container-mounts=/snap/k1:/r,"
        "/data/imagenet:/data/imagenet:ro,"
        "/data/weights:/data/weights:ro,"
        "/s/k1:/s/k1"
    )


def test_render_container_args_cpu_only():
    """CPU-only jobs skip the GPU environment wiring."""
    spec = ContainerSpec(image="/i", repo="/r", repo_source="/snap/k1", scratch="/s")
    args = _render_container_args(spec, gpus=0)
    assert not any("NVIDIA" in a for a in args)


def test_render_sbatch_with_container():
    """A containerized job gets the pyxis flags and the unshare -n script."""
    spec = ContainerSpec(image="/i", repo="/r", repo_source="/snap/k1", scratch="/s/k1")
    args = _render_sbatch(
        "faberon:exp-1",
        "minerva",
        ["python", "train.py"],
        cwd="/s/k1",
        time_limit=60,
        home="/home/tester",
        container=spec,
    )
    assert args[-2] == "--wrap"
    assert args[-1] == _render_script(
        ["python", "train.py"],
        drop_network=True,
        home="/home/tester",
        uv_cache_dir="/s/k1/.uv-cache",
        uv_python=config.job_python(),
        cwd="/s/k1",
    )
    assert args[1:7] == [
        "--parsable",
        "--account=minerva",
        "--job-name=faberon:exp-1",
        "--gres=gpu:1",
        "--time=60",
        "--chdir=/s/k1",
    ]
    assert args[7:-2] == _render_container_args(spec, gpus=1)


def test_render_script():
    """The batch script is a strict sh script that execs the quoted command."""
    script = _render_script(["echo", "a b", "$X"])
    assert script.startswith("#!/bin/sh\nset -eu\nexec ")
    assert "echo 'a b' '$X'" in script


def test_render_sbatch():
    """The sbatch argv carries job name, account, GPU, time limit, cwd, and script."""
    args = _render_sbatch(
        "faberon:exp-1",
        "minerva",
        ["uv", "run", "train.py"],
        cwd="/home/u/repo",
        time_limit=240,
    )
    assert args[0] == "sbatch"
    assert args[1:8] == [
        "--parsable",
        "--account=minerva",
        "--job-name=faberon:exp-1",
        "--gres=gpu:1",
        "--time=240",
        "--chdir=/home/u/repo",
        "--wrap",
    ]
    assert args[8] == _render_script(["uv", "run", "train.py"])


def test_render_sbatch_job_resources():
    """Numeric CPU and memory settings render their Slurm resource flags."""
    args = _render_sbatch(
        "faberon:exp-1",
        "minerva",
        ["uv", "run", "train.py"],
        gpus=0,
        cpus=4,
        memory=16,
        cwd="/home/u/repo",
        time_limit=240,
    )
    assert "--cpus-per-task=4" in args
    assert "--mem=16G" in args
    assert not any(arg.startswith("--gres=") for arg in args)


@pytest.mark.parametrize(
    "walltime,max_walltime,expected",
    [
        (120, None, 120),  # no cap set: request passes through
        (60, 240, 60),  # under the cap: unchanged
        (240, 120, 120),  # over the cap: clamped
        (120, 120, 120),  # exactly at the cap: unchanged
        (1, 1, 1),  # smallest valid values
    ],
)
def test_effective_walltime(walltime, max_walltime, expected, image):
    """The walltime is clamped to the configured cap, unchanged at or under it."""
    executor = SlurmExecutor(
        "minerva", container_image=image, max_walltime=max_walltime
    )
    request = SubmitRequest(
        argv=["echo", "hello"],
        submission_key="k",
        walltime=walltime,
        output_path="/o",
        cwd="/r",
        sha="0" * 40,
    )
    assert executor._get_effective_walltime(request) == expected


def test_effective_walltime_no_cap(image):
    """Without a configured cap, the requested walltime passes through."""
    executor = SlurmExecutor("minerva", container_image=image)
    request = SubmitRequest(
        argv=["echo", "hello"],
        submission_key="k",
        walltime=90,
        output_path="/o",
        cwd="/r",
        sha="0" * 40,
    )
    assert executor._get_effective_walltime(request) == 90


@pytest.mark.parametrize(
    "gpus,max_gpus,expected",
    [
        (4, None, 4),  # no cap set: request passes through
        (2, 4, 2),  # under the cap: unchanged
        (8, 4, 4),  # over the cap: clamped
        (4, 4, 4),  # exactly at the cap: unchanged
        (1, 1, 1),  # smallest valid values
    ],
)
def test_effective_gpus(gpus, max_gpus, expected, image):
    executor = SlurmExecutor("minerva", container_image=image, max_gpus=max_gpus)
    request = SubmitRequest(
        argv=["echo", "hello"],
        submission_key="k",
        walltime=90,
        gpus=gpus,
        output_path="/o",
        cwd="/r",
        sha="0" * 40,
    )
    assert executor._get_effective_gpus(request) == expected


def test_gpu_clamp_warning(caplog, image):
    executor = SlurmExecutor("minerva", container_image=image, max_gpus=4)
    request = SubmitRequest(
        argv=["echo", "hello"],
        submission_key="k",
        walltime=90,
        gpus=8,
        output_path="/o",
        cwd="/r",
        sha="0" * 40,
    )
    with caplog.at_level(logging.WARNING, logger="faberon.executor.slurm"):
        assert executor._get_effective_gpus(request) == 4
    assert "requested 8 GPUs, clamped to the deployment cap of 4" in caplog.text


def test_walltime_clamp_warning(caplog, image):
    executor = SlurmExecutor("minerva", container_image=image, max_walltime=60)
    request = SubmitRequest(
        argv=["echo", "hello"],
        submission_key="k",
        walltime=90,
        output_path="/o",
        cwd="/r",
        sha="0" * 40,
    )
    with caplog.at_level(logging.WARNING, logger="faberon.executor.slurm"):
        assert executor._get_effective_walltime(request) == 60
    assert "requested 90 min, clamped to the deployment cap of 60" in caplog.text


def test_submit_job_resources_cpu(tmp_path, monkeypatch):
    """Submit forwards CPU and memory and allocates no GPU for a zero request."""
    repo = make_repo(tmp_path)
    sha = _git(repo, "rev-parse", "HEAD")
    image = tmp_path / "img.sqsh"
    image.touch()
    executor = SlurmExecutor(
        "minerva", container_image=str(image), job_cpus=4, job_memory=16
    )
    real_run = subprocess.run
    calls: list[list[str]] = []
    job_envs: list[dict] = []

    def fake_run(args, **kwargs):
        if args[0] in ("sbatch", "squeue", "sacct", "scancel"):
            calls.append(list(args))
            if args[0] == "sbatch":
                job_envs.append(kwargs["env"])
            stdout = "424242\n" if args[0] == "sbatch" else ""
            return subprocess.CompletedProcess(args, 0, stdout, "")
        return real_run(args, **kwargs)

    monkeypatch.setattr("faberon.executor.slurm.subprocess.run", fake_run)
    monkeypatch.delenv("NVIDIA_VISIBLE_DEVICES", raising=False)
    request = SubmitRequest(
        argv=["python3", "train.py"],
        submission_key="k1",
        walltime=10,
        gpus=0,
        output_path=str(repo / ".faberon" / "k1.out"),
        cwd=str(repo),
        sha=sha,
    )

    result = executor.submit(request)

    assert result.gpus == 0
    sbatch = next(c for c in calls if c[0] == "sbatch")
    assert "--cpus-per-task=4" in sbatch
    assert "--mem=16G" in sbatch
    assert not any(arg.startswith("--gres=") for arg in sbatch)
    assert not any("NVIDIA_VISIBLE_DEVICES" in arg for arg in sbatch)
    assert "NVIDIA_VISIBLE_DEVICES" not in job_envs[0]


def test_submit_uv_cache(tmp_path, monkeypatch):
    """The job runs in the snapshot (repo path) with a writable uv cache."""
    repo = make_repo(tmp_path)
    sha = _git(repo, "rev-parse", "HEAD")
    image = tmp_path / "img.sqsh"
    image.touch()
    executor = SlurmExecutor("minerva", container_image=str(image))
    real_run = subprocess.run
    calls: list[list[str]] = []

    def fake_run(args, **kwargs):
        if args[0] in ("sbatch", "squeue", "sacct", "scancel"):
            calls.append(list(args))
            stdout = "424242\n" if args[0] == "sbatch" else ""
            return subprocess.CompletedProcess(args, 0, stdout, "")
        # git/tar for the snapshot export run for real.
        return real_run(args, **kwargs)

    monkeypatch.setattr("faberon.executor.slurm.subprocess.run", fake_run)
    monkeypatch.setenv("HOME", "/home/tester")

    request = SubmitRequest(
        argv=["uv", "run", "--frozen", "train.py"],
        submission_key="k1",
        walltime=10,
        output_path=str(repo / ".faberon" / "k1.out"),
        cwd=str(repo),
        sha=sha,
    )
    result = executor.submit(request)

    assert result.job_id == "424242"
    sbatch = next(c for c in calls if c[0] == "sbatch")
    assert f"--chdir={repo}" in sbatch
    script = sbatch[sbatch.index("--wrap") + 1]
    scratch = repo / ".faberon" / "scratch" / "k1"
    assert "export HOME=/home/tester" in script
    assert f"export UV_CACHE_DIR={scratch}/.uv-cache" in script
    assert f"export UV_PYTHON={config.job_python()}" in script
    assert "export UV_PYTHON_DOWNLOADS=never" in script
    assert "exec unshare -n uv run --frozen train.py" in script


def test_submit_scrubs_env(tmp_path, monkeypatch):
    """Dependency sync and jobs never carry the config's [env] credentials."""
    repo = make_repo(tmp_path)
    sha = _git(repo, "rev-parse", "HEAD")
    image = tmp_path / "img.sqsh"
    image.touch()
    executor = SlurmExecutor("minerva", container_image=str(image))
    monkeypatch.setattr(config, "env_table", lambda: {"OPENROUTER_API_KEY": "x"})
    monkeypatch.setenv("OPENROUTER_API_KEY", "x")
    monkeypatch.setenv("KEEP_ME", "1")
    sync_envs: list[dict] = []
    monkeypatch.setattr(
        "faberon.executor.slurm.image_mod.sync_in_image",
        lambda snapshot, repo, image, env: sync_envs.append(env),
    )
    real_run = subprocess.run
    job_envs: list[dict] = []

    def fake_run(args, **kwargs):
        if args[0] in ("sbatch", "squeue", "sacct", "scancel"):
            if args[0] == "sbatch":
                job_envs.append(kwargs["env"])
            stdout = "424242\n" if args[0] == "sbatch" else ""
            return subprocess.CompletedProcess(args, 0, stdout, "")
        # git/tar for the snapshot export run for real.
        return real_run(args, **kwargs)

    monkeypatch.setattr("faberon.executor.slurm.subprocess.run", fake_run)
    request = SubmitRequest(
        argv=["python3", "train.py"],
        submission_key="k1",
        walltime=10,
        output_path=str(repo / ".faberon" / "k1.out"),
        cwd=str(repo),
        sha=sha,
    )
    executor.submit(request)

    assert len(sync_envs) == 1
    assert len(job_envs) == 1
    for env in sync_envs + job_envs:
        assert "OPENROUTER_API_KEY" not in env
        assert env["KEEP_ME"] == "1"
    assert job_envs[0]["NVIDIA_VISIBLE_DEVICES"] == "all"


def test_cleanup(tmp_path):
    """Cleanup drops the snapshot and the uv cache; scratch outputs stay."""
    repo = make_repo(tmp_path)
    snapshot = export_snapshot(repo, _git(repo, "rev-parse", "HEAD"), "k1")
    image = tmp_path / "img.sqsh"
    image.touch()
    executor = SlurmExecutor("minerva", container_image=str(image))
    scratch = repo / ".faberon" / "scratch" / "k1"
    cache = scratch / ".uv-cache"
    cache.mkdir(parents=True)
    (scratch / "result.txt").write_text("keep me\n")

    executor.cleanup(cwd=str(repo), submission_key="k1")

    assert not snapshot.exists()
    assert not cache.exists()
    assert (scratch / "result.txt").read_text() == "keep me\n"


def test_submit_sync_failure(tmp_path, monkeypatch):
    """A failed in-image sync fails the submit before sbatch."""
    repo = make_repo(tmp_path)
    sha = _git(repo, "rev-parse", "HEAD")
    image = tmp_path / "img.sqsh"
    image.touch()
    executor = SlurmExecutor("minerva", container_image=str(image))

    def _fail(*a):
        raise RuntimeError("uv sync failed: resolution failed")

    monkeypatch.setattr("faberon.executor.slurm.image_mod.sync_in_image", _fail)
    real_run = subprocess.run
    calls: list[list[str]] = []

    def fake_run(args, **kwargs):
        if args[0] in ("sbatch", "squeue", "sacct", "scancel"):
            calls.append(list(args))
            return subprocess.CompletedProcess(args, 0, "", "")
        return real_run(args, **kwargs)

    monkeypatch.setattr("faberon.executor.slurm.subprocess.run", fake_run)
    request = SubmitRequest(
        argv=["python3", "train.py"],
        submission_key="k1",
        walltime=10,
        output_path=str(repo / ".faberon" / "k1.out"),
        cwd=str(repo),
        sha=sha,
    )
    with pytest.raises(RuntimeError, match="uv sync failed"):
        executor.submit(request)
    assert "sbatch" not in [c[0] for c in calls]


def test_submit_no_uv_lock(tmp_path, monkeypatch):
    """A make/cargo campaign (no uv.lock) submits with the sync a no-op."""
    repo = make_repo(tmp_path)
    sha = _git(repo, "rev-parse", "HEAD")
    image = tmp_path / "img.sqsh"
    image.touch()
    executor = SlurmExecutor("minerva", container_image=str(image))
    real_run = subprocess.run

    def fake_run(args, **kwargs):
        if args[0] in ("sbatch", "squeue", "sacct", "scancel"):
            stdout = "424242\n" if args[0] == "sbatch" else ""
            return subprocess.CompletedProcess(args, 0, stdout, "")
        return real_run(args, **kwargs)

    monkeypatch.setattr("faberon.executor.slurm.subprocess.run", fake_run)
    request = SubmitRequest(
        argv=["make", "test"],
        submission_key="k1",
        walltime=10,
        output_path=str(repo / ".faberon" / "k1.out"),
        cwd=str(repo),
        sha=sha,
    )
    assert executor.submit(request).job_id == "424242"


@pytest.mark.parametrize(
    "exit_string,expected",
    [
        ("0:0", 0),
        ("2:0", 2),
        ("0:9", 0),
        ("", None),
        ("abc:0", None),
    ],
)
def test_parse_exit_code(exit_string, expected):
    """sacct's exit string parses to an int or None."""
    assert _parse_exit_code(exit_string) == expected


@pytest.mark.parametrize(
    "line,expected",
    [
        ("COMPLETED|0:0|90", ("COMPLETED", "0:0", "90")),
        ("FAILED|2:0|5", ("FAILED", "2:0", "5")),
        (
            "CANCELLED by 1807600296|0:0|3723",
            ("CANCELLED by 1807600296", "0:0", "3723"),
        ),
    ],
)
def test_parse_sacct_line(line, expected):
    """A sacct line splits into state, exit code, and elapsed seconds."""
    assert _parse_sacct_line(line) == expected


@pytest.mark.parametrize(
    "slurm_state,exit_string,expected_state,expected_exit",
    [
        ("COMPLETED", "0:0", JobState.COMPLETED, 0),
        ("FAILED", "2:0", JobState.FAILED, 2),
        ("CANCELLED", "0:0", JobState.CANCELLED, None),
        ("CANCELLED by 1807600296", "0:0", JobState.CANCELLED, None),
        ("TIMEOUT", "0:0", JobState.FAILED, 0),
        ("OUT_OF_MEMORY", "0:0", JobState.FAILED, 0),
        ("RUNNING", "0:0", JobState.RUNNING, None),
        ("PENDING", "0:0", JobState.RUNNING, None),
        ("PREEMPTED", "0:0", JobState.RUNNING, None),
    ],
)
def test_map_state(slurm_state, exit_string, expected_state, expected_exit):
    """Slurm states map to job states, with elapsed only for terminal jobs."""
    assert _map_state(slurm_state, exit_string, 60.0) == (
        expected_state,
        expected_exit,
        60.0 if expected_state != JobState.RUNNING else None,
    )


def test_map_state_unknown_raises():
    """An unmapped Slurm state raises an error."""
    with pytest.raises(ValueError):
        _map_state("UNKNOWN_ISSUE", "0:0")


def test_jobinfo_terminal_requires_elapsed():
    """A terminal JobInfo without elapsed seconds is invalid."""
    with pytest.raises(ValueError, match="elapsed_seconds"):
        JobInfo(job_id="j1", state=JobState.COMPLETED, elapsed_seconds=None)


def test_jobinfo_running_allows_no_elapsed():
    """A running JobInfo lacks info on elapsed seconds."""
    info = JobInfo(job_id="j1", state=JobState.RUNNING, elapsed_seconds=None)
    assert info.elapsed_seconds is None
