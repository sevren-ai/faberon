"""Unit tests for the per-job repo snapshot (faberon.executor.snapshot).

The snapshot is the job container's view of the experiment: the pinned
commit's tracked tree, never the live repo or its .git.
"""

import shutil
import subprocess
from pathlib import Path

import pytest

from faberon.executor.snapshot import (
    _get_snapshot_path,
    _rewrite_shebangs,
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


def test_binary_executables(tmp_path):
    """Compiled executables in bin/ (cmake, ninja wheels) are left alone."""
    bindir = tmp_path / ".venv" / "bin"
    bindir.mkdir(parents=True)
    script = bindir / "tool"
    script.write_text(f"#!{tmp_path}/.venv/bin/python3\nprint('hi')\n")
    binary = bindir / "ninja"
    payload = b"\x7fELF\x02\x01\x01\x00" + bytes(range(256)) * 4
    binary.write_bytes(payload)

    _rewrite_shebangs(tmp_path / ".venv", Path("/repo/.venv"))

    assert script.read_text().startswith("#!/repo/.venv/bin/python3\n")
    assert binary.read_bytes() == payload


def test_rewrite_shebangs_long_path(tmp_path):
    """Over-length interpreter paths sit on line 2 behind #!/bin/sh."""
    bindir = tmp_path / ".venv" / "bin"
    bindir.mkdir(parents=True)
    script = bindir / "tool"
    script.write_text(
        "#!/bin/sh\n"
        f"'''exec' '{tmp_path}/.venv/bin/python3' \"$0\" \"$@\"\n"
        "' '''\n"
        "print('hi')\n"
    )

    _rewrite_shebangs(tmp_path / ".venv", Path("/repo/.venv"))

    assert script.read_text() == (
        "#!/bin/sh\n"
        "'''exec' '/repo/.venv/bin/python3' \"$0\" \"$@\"\n"
        "' '''\n"
        "print('hi')\n"
    )


_PYPROJECT = '[project]\nname = "t"\nversion = "0.1.0"\nrequires-python = ">=3.10"\n'


def _commit_deps(repo: Path) -> str:
    """Add a minimal uv project and commit it; return the new sha."""
    (repo / "pyproject.toml").write_text(_PYPROJECT)
    (repo / "uv.lock").write_text("version = 1\n")
    _git(repo, "add", "pyproject.toml", "uv.lock")
    _git(repo, "commit", "-m", "deps")
    return _head(repo)


_REAL_RUN = subprocess.run


class _UvFake:
    """subprocess.run stand-in: real git/tar calls, faked ``uv sync``."""

    def __init__(self, fail: bool = False):
        self.fail = fail
        self.calls: list[list[str]] = []

    def __call__(self, args, **kwargs):
        if Path(args[0]).name == "uv":
            self.calls.append(list(args))
            if self.fail:
                return subprocess.CompletedProcess(args, 1, "", "resolution failed")
            (Path(kwargs["cwd"]) / ".venv").mkdir()
            return subprocess.CompletedProcess(args, 0, "", "")
        return _REAL_RUN(args, **kwargs)


def test_export_without_uv(tmp_path, monkeypatch):
    """No lockfile: no venv, no uv call."""
    repo = make_repo(tmp_path)
    fake = _UvFake()
    monkeypatch.setattr("faberon.executor.snapshot.subprocess.run", fake)

    snap = export_snapshot(repo, _head(repo), "k")
    assert not (snap / ".venv").exists()
    assert fake.calls == []


def test_export_syncs_uv(tmp_path, monkeypatch):
    """A repo with uv.lock gets a synced .venv inside its snapshot."""
    repo = make_repo(tmp_path)
    sha = _commit_deps(repo)
    fake = _UvFake()
    monkeypatch.setattr("faberon.executor.snapshot.subprocess.run", fake)

    snap = export_snapshot(repo, sha, "k")

    assert (snap / ".venv").is_dir()
    [sync] = fake.calls
    assert "sync" in sync
    assert "--locked" in sync
    assert "--no-build" in sync
    assert "--no-install-project" in sync
    assert "--link-mode=copy" in sync
    assert "/usr/bin/python3" in sync


def test_export_interpreter(tmp_path, monkeypatch):
    """The sync pins the configured job_python, not a hardcoded path."""
    repo = make_repo(tmp_path)
    sha = _commit_deps(repo)
    fake = _UvFake()
    monkeypatch.setattr("faberon.executor.snapshot.subprocess.run", fake)
    monkeypatch.setattr(
        "faberon.executor.snapshot.config.job_python", lambda: "/opt/python3.13"
    )

    export_snapshot(repo, sha, "k")

    [sync] = fake.calls
    assert "/opt/python3.13" in sync
    assert "/usr/bin/python3" not in sync


def test_export_sync_failure(tmp_path, monkeypatch):
    """A failed sync raises; neither the final dir nor a temp sibling survives."""
    repo = make_repo(tmp_path)
    sha = _commit_deps(repo)
    monkeypatch.setattr("faberon.executor.snapshot.subprocess.run", _UvFake(fail=True))

    with pytest.raises(RuntimeError, match="uv sync failed"):
        export_snapshot(repo, sha, "k")
    final = _get_snapshot_path(repo, "k")
    assert not final.exists()
    assert list(final.parent.iterdir()) == []


def test_export_timeouts(tmp_path, monkeypatch):
    """The archive extract and the uv sync carry timeouts: no wedged submit."""
    repo = make_repo(tmp_path)
    sha = _commit_deps(repo)
    real_run = subprocess.run
    run_kwargs: dict[str, dict] = {}

    def fake_run(args, **kwargs):
        if args[0] == "tar":
            run_kwargs["tar"] = kwargs
            return real_run(args, **kwargs)
        run_kwargs["sync"] = kwargs
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr("faberon.executor.snapshot.subprocess.run", fake_run)
    export_snapshot(repo, sha, "k")

    assert "timeout" in run_kwargs["tar"]
    assert "timeout" in run_kwargs["sync"]


def test_export_no_uv(tmp_path, monkeypatch):
    """A locked repo with no uv on the login node fails with a clear message."""
    repo = make_repo(tmp_path)
    sha = _commit_deps(repo)
    monkeypatch.setattr("faberon.executor.snapshot.shutil.which", lambda cmd: None)

    with pytest.raises(RuntimeError, match="no uv is on PATH"):
        export_snapshot(repo, sha, "k")


def test_export_real_uv(tmp_path):
    """The sync flags work against the real uv: an empty project syncs offline."""
    if shutil.which("uv") is None or not Path("/usr/bin/python3").exists():
        pytest.skip("needs uv and /usr/bin/python3 on this machine")
    repo = make_repo(tmp_path)
    (repo / "pyproject.toml").write_text(_PYPROJECT)
    subprocess.run(["uv", "lock"], cwd=repo, check=True, capture_output=True)
    _git(repo, "add", "pyproject.toml", "uv.lock")
    _git(repo, "commit", "-m", "deps")

    snap = export_snapshot(repo, _head(repo), "k")

    assert (snap / ".venv").is_dir()
    assert (snap / ".venv" / "bin" / "python").exists()


def test_export_console_scripts(tmp_path):
    """Console-script shebangs resolve in the job: at {repo}/.venv, not the temp dir."""
    if shutil.which("uv") is None or not Path("/usr/bin/python3").exists():
        pytest.skip("needs uv and /usr/bin/python3 on this machine")
    repo = make_repo(tmp_path)
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "t"\nversion = "0.1.0"\nrequires-python = ">=3.10"\n'
        'dependencies = ["markdown>=3"]\n'
    )
    subprocess.run(["uv", "lock"], cwd=repo, check=True, capture_output=True)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "deps")

    snap = export_snapshot(repo, _head(repo), "k")

    shebang = (snap / ".venv" / "bin" / "markdown_py").read_text().splitlines()[0]
    assert shebang == f"#!{repo}/.venv/bin/python"
