"""Unit tests for the image build backends (faberon.image).

The docker/podman path is covered through the CLI tests (monkeypatched
subprocess); these cover the enroot builder, which reproduces a
Containerfile's FROM/RUN/COPY --from with create/start/export alone.
"""

import subprocess
from pathlib import Path

import pytest

from faberon.image import (
    ImageBuildError,
    _as_uri,
    _builder,
    _enroot_build,
    _no_builder_message,
    _parse_containerfile,
    build_image,
)

_REFERENCE = (
    "FROM ubuntu:24.04\n"
    "\n"
    "RUN apt-get update && apt-get install -y --no-install-recommends \\\n"
    "        ca-certificates \\\n"
    "        python3 \\\n"
    "        python3-venv \\\n"
    "    && rm -rf /var/lib/apt/lists/*\n"
    "\n"
    "COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv\n"
)


def _containerfile(tmp_path, body: str = _REFERENCE) -> Path:
    path = tmp_path / "Containerfile"
    path.write_text(body)
    return path


def test_parse_reference_containerfile(tmp_path):
    """FROM, RUN (with continuations), and COPY --from all parse."""
    from_image, runs, copies = _parse_containerfile(_containerfile(tmp_path))
    assert from_image == "ubuntu:24.04"
    assert runs == [
        "apt-get update && apt-get install -y --no-install-recommends "
        "ca-certificates python3 python3-venv && rm -rf /var/lib/apt/lists/*"
    ]
    assert copies == [("ghcr.io/astral-sh/uv:latest", "/uv", "/usr/local/bin/uv")]


def test_parse_rejects_unsupported(tmp_path):
    """Instructions outside FROM/RUN/COPY--from fail with a clear error."""
    path = _containerfile(tmp_path, "FROM ubuntu:24.04\nENV A=1\n")
    with pytest.raises(ImageBuildError, match="does not support ENV"):
        _parse_containerfile(path)


def test_parse_rejects_multi_stage(tmp_path):
    """A second FROM stage is beyond the enroot builder."""
    path = _containerfile(tmp_path, "FROM a\nFROM b\n")
    with pytest.raises(ImageBuildError, match="one FROM stage"):
        _parse_containerfile(path)


def test_parse_rejects_missing_from(tmp_path):
    path = _containerfile(tmp_path, "RUN true\n")
    with pytest.raises(ImageBuildError, match="no FROM line"):
        _parse_containerfile(path)


def test_as_uri():
    """Bare references get docker://; schemes pass through unchanged."""
    assert _as_uri("ubuntu:24.04") == "docker://ubuntu:24.04"
    assert (
        _as_uri("ghcr.io/astral-sh/uv:latest") == "docker://ghcr.io/astral-sh/uv:latest"
    )
    assert _as_uri("docker://alpine:3") == "docker://alpine:3"


class _Recorder:
    """A subprocess.run stand-in that records argv and returns success."""

    def __init__(self, fail_on: str | None = None):
        self.argv: list[list[str]] = []
        self.fail_on = fail_on

    def __call__(self, args, **kwargs):
        self.argv.append(list(args))
        rc = 1 if self.fail_on is not None and self.fail_on in args else 0
        return subprocess.CompletedProcess(args, rc, "", "boom" if rc else "")


def _enroot_paths(recorder: _Recorder) -> list[str]:
    """The enroot subcommands in call order (import/create/start/export/remove)."""
    return [args[1] for args in recorder.argv if args[0] == "enroot"]


def test_enroot_build_sequence(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """The cycle: import base, create, RUN steps, COPY sources, export, cleanup."""
    recorder = _Recorder()
    monkeypatch.setattr(subprocess, "run", recorder)
    monkeypatch.setenv("ENROOT_DATA_PATH", str(tmp_path / "enroot-data"))
    replaced: list[tuple[str, str]] = []
    monkeypatch.setattr("os.replace", lambda src, dst: replaced.append((src, dst)))
    output = tmp_path / "out" / "faberon.sqsh"

    _enroot_build(_containerfile(tmp_path), output, {})

    subcommands = _enroot_paths(recorder)
    assert subcommands[:3] == ["import", "create", "start"]
    assert subcommands[3:6] == ["import", "create", "start"]
    assert subcommands[6] == "export"
    assert subcommands[7:] == ["remove", "remove"]

    # The RUN step executes the joined apt-get line as root, writable.
    run_call = next(a for a in recorder.argv if a[1] == "start" and "sh" in a)
    assert "--root" in run_call and "-w" in run_call
    assert "apt-get update" in run_call[-1]

    # The COPY step mounts the source rootfs read-only and copies the file.
    copy_call = [a for a in recorder.argv if a[1] == "start" and "sh" in a][-1]
    mount = copy_call[copy_call.index("-m") + 1]
    assert mount.endswith(":/mnt/src:ro")
    assert str(tmp_path / "enroot-data") in mount
    assert "cp -f /mnt/src/uv /usr/local/bin/uv" in copy_call[-1]

    # The export renames atomically onto the output path.
    assert len(replaced) == 1
    assert str(replaced[0][1]) == str(output)
    # The temp export is gone, and the build containers were force-removed.
    assert list(output.parent.glob("*.tmp")) == []
    removes = [a for a in recorder.argv if a[1] == "remove"]
    assert all("-f" in a for a in removes)


def test_enroot_build_failure_cleans_up(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """A failed step raises and still removes build containers and temp files."""
    recorder = _Recorder(fail_on="import")
    monkeypatch.setattr(subprocess, "run", recorder)
    monkeypatch.setenv("ENROOT_DATA_PATH", str(tmp_path / "enroot-data"))
    output = tmp_path / "out" / "faberon.sqsh"

    with pytest.raises(ImageBuildError, match="enroot import failed"):
        _enroot_build(_containerfile(tmp_path), output, {})

    assert not output.exists()
    assert list(output.parent.glob("*.tmp")) == []
    subcommands = _enroot_paths(recorder)
    assert subcommands[-1] == "remove"  # cleanup ran despite the failure


def test_builder_falls_back_to_enroot(monkeypatch: pytest.MonkeyPatch):
    """No docker and no podman: enroot is the builder."""
    monkeypatch.setattr(
        "shutil.which",
        lambda cmd: "/usr/bin/enroot" if cmd == "enroot" else None,
    )
    argv, scheme, extra = _builder()
    assert scheme == "enroot"
    assert argv == ["/usr/bin/enroot"]
    assert extra == {}


def test_build_image_uses_enroot_when_no_docker(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    """With only enroot available, build_image takes the cycle, not docker build."""
    monkeypatch.setattr("faberon.image._builder", lambda: (["enroot"], "enroot", {}))
    called: list[tuple[Path, Path]] = []
    monkeypatch.setattr(
        "faberon.image._enroot_build",
        lambda containerfile, output, env: called.append((containerfile, output)),
    )
    containerfile = _containerfile(tmp_path)
    output = tmp_path / "out.sqsh"
    build_image(containerfile, output)
    assert called == [(containerfile, output)]


def test_no_builder_message_hints(monkeypatch: pytest.MonkeyPatch, tmp_path):
    """The manual recipe names the enroot route when enroot is absent."""
    monkeypatch.setattr("shutil.which", lambda cmd: None)
    message = _no_builder_message(tmp_path / "out.sqsh")
    assert "install enroot" in message
    assert "docker-archive://" in message

    monkeypatch.setattr(
        "shutil.which",
        lambda cmd: (
            "/usr/bin/dockerd-rootless.sh" if cmd == "dockerd-rootless.sh" else None
        ),
    )
    message = _no_builder_message(tmp_path / "out.sqsh")
    assert "dockerd-rootless.sh" in message
