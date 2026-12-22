"""Unit tests for the image build backends (faberon.image).

The docker/podman path is covered through the CLI tests (monkeypatched
subprocess); these cover the enroot builder, which reproduces a
Containerfile's FROM/RUN with create/start/export alone.
"""

import os
import subprocess
from pathlib import Path

import pytest

from faberon import config
from faberon.image import (
    ImageBuildError,
    _as_uri,
    _check_enroot_supports_digests,
    _enroot_build,
    _get_builder,
    _get_default_containerfile,
    _parse_containerfile,
    _render_no_builder_message,
    _write_file_hash,
    build_image,
    image_is_current,
    resolve_containerfile,
    sync_in_image,
)

_UV_URL = (
    "https://github.com/astral-sh/uv/releases/download/0.13.13/"
    "uv-x86_64-unknown-linux-gnu.tar.gz"
)
_REFERENCE = (
    "FROM ubuntu:24.04\n"
    "\n"
    "RUN apt-get update && apt-get install -y --no-install-recommends \\\n"
    "        ca-certificates \\\n"
    "        curl \\\n"
    "        python3 \\\n"
    "        python3-venv \\\n"
    "    && rm -rf /var/lib/apt/lists/*\n"
    "\n"
    f"RUN curl -LsSf {_UV_URL} -o /tmp/uv.tar.gz \\\n"
    "    && tar -xzf /tmp/uv.tar.gz -C /tmp \\\n"
    "    && cp /tmp/uv-x86_64-unknown-linux-gnu/uv /usr/local/bin/uv\n"
)


def _containerfile(tmp_path, body: str = _REFERENCE) -> Path:
    path = tmp_path / "Containerfile"
    path.write_text(body)
    return path


def test_parse_reference_containerfile(tmp_path):
    """FROM and both RUN lines (with continuations) parse."""
    from_image, runs = _parse_containerfile(_containerfile(tmp_path))
    assert from_image == "ubuntu:24.04"
    assert runs == [
        "apt-get update && apt-get install -y --no-install-recommends "
        "ca-certificates curl python3 python3-venv && rm -rf /var/lib/apt/lists/*",
        f"curl -LsSf {_UV_URL} -o /tmp/uv.tar.gz "
        "&& tar -xzf /tmp/uv.tar.gz -C /tmp "
        "&& cp /tmp/uv-x86_64-unknown-linux-gnu/uv /usr/local/bin/uv",
    ]


def test_parse_rejects_unsupported(tmp_path):
    """Instructions outside FROM/RUN fail with a clear error."""
    path = _containerfile(tmp_path, "FROM ubuntu:24.04\nENV A=1\n")
    with pytest.raises(ImageBuildError, match="does not support ENV"):
        _parse_containerfile(path)


def test_parse_drops_comments(tmp_path):
    """A comment line inside a multi-line RUN is dropped, not joined in."""
    body = (
        "FROM ubuntu:24.04\n"
        "RUN apt-get update && apt-get install -y \\\n"
        "        ca-certificates \\\n"
        "        # pin the version\n"
        "        curl\n"
    )
    from_image, runs = _parse_containerfile(_containerfile(tmp_path, body))
    assert from_image == "ubuntu:24.04"
    assert runs == ["apt-get update && apt-get install -y ca-certificates curl"]


def test_parse_from_with_platform(tmp_path):
    """FROM --platform=<p> <image> resolves to the image, not the flag."""
    from_image, _ = _parse_containerfile(
        _containerfile(tmp_path, "FROM --platform=linux/amd64 ubuntu:24.04 AS base\n")
    )
    assert from_image == "ubuntu:24.04"


def test_parse_rejects_exec_form_run(tmp_path):
    """Exec-form RUN (a JSON argv) is rejected with a clear error."""
    path = _containerfile(tmp_path, 'FROM ubuntu:24.04\nRUN ["python3", "train.py"]\n')
    with pytest.raises(ImageBuildError, match="shell-form"):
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


def test_default_containerfile_resolves_from_any_cwd(tmp_path, monkeypatch):
    """The reference Containerfile ships in the package, independent of cwd."""
    monkeypatch.chdir(tmp_path)
    path = _get_default_containerfile()
    assert path.name == "Containerfile.python"
    assert path.parent.name == "containerfiles"
    assert path.is_file()
    assert (path.parent / "Containerfile.python-cuda").is_file()


def test_packaged_containerfiles_enroot():
    """The shipped Containerfiles must build with the enroot backend: FROM/RUN only."""
    for path in _get_default_containerfile().parent.iterdir():
        from_image, runs = _parse_containerfile(path)
        assert from_image, path
        assert runs, path
        for run in runs:
            subprocess.run(["sh", "-n", "-c", run], check=True)


def test_enroot_enroot_v4(monkeypatch):
    """Digest-pinned bases fail clearly below enroot 4.0.0; tag-only skips the probe."""
    calls = []
    version = "3.4.1\n"

    def fake_run(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout=version, stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(ImageBuildError, match="4.0.0"):
        _check_enroot_supports_digests("ubuntu:24.04@sha256:abc", {})
    # enroot 4 imports digest refs.
    version = "4.2.1\n"
    _check_enroot_supports_digests("ubuntu:24.04@sha256:abc", {})
    # A tag-only FROM never triggers the version probe.
    calls.clear()
    _check_enroot_supports_digests("ubuntu:24.04", {})
    assert calls == []


def test_cuda_containerfile_python():
    """Triton has Python headers and the toolkit's unversioned linker stub."""
    path = _get_default_containerfile().parent / "Containerfile.python-cuda"
    text = path.read_text()
    assert "python3-dev" in text
    assert "/usr/local/cuda/lib64/stubs/libcuda.so" in text
    assert '"/usr/lib/$(gcc -print-multiarch)/libcuda.so"' in text


def test_containerfiles_build_inputs():
    """The base image and uv release archives have immutable references and hashes."""
    for path in _get_default_containerfile().parent.iterdir():
        from_image, runs = _parse_containerfile(path)
        assert "@sha256:" in from_image, path
        install = next(r for r in runs if "releases/download/0.13.13" in r)
        assert "https://astral.sh/uv/" not in install, path
        assert "install.sh" not in install, path
        assert "sha256sum -c" in install, path
        assert "x86_64" in install and "aarch64" in install, path


def test_resolve_containerfile_by_name():
    """Bare names of the packaged Containerfiles resolve into the package."""
    assert resolve_containerfile("Containerfile.python") == _get_default_containerfile()
    cuda = resolve_containerfile("Containerfile.python-cuda")
    assert cuda.name == "Containerfile.python-cuda"
    assert cuda.parent == _get_default_containerfile().parent


def test_resolve_containerfile_by_path(tmp_path):
    """Anything with a directory component is taken as is, existing or not."""
    assert resolve_containerfile(tmp_path / "Containerfile.python") == (
        tmp_path / "Containerfile.python"
    )
    assert resolve_containerfile("missing/Containerfile.python") == Path(
        "missing/Containerfile.python"
    )
    # pathlib normalizes ./ away, so this is a bare name: packaged, like the
    # name alone.
    assert (
        resolve_containerfile("./Containerfile.python") == _get_default_containerfile()
    )


def test_image_is_current(tmp_path):
    """Current requires the image and checks content, not timestamps"""
    containerfile = tmp_path / "Containerfile"
    containerfile.write_text("FROM ubuntu:24.04\n")
    output = tmp_path / "img.sqsh"

    assert not image_is_current(containerfile, output)  # no image
    output.touch()
    assert not image_is_current(containerfile, output)  # no provenance
    _write_file_hash(containerfile, output)
    # Content, not timestamps: an older mtime changes nothing.
    os.utime(containerfile, (0, 0))
    assert image_is_current(containerfile, output)


def test_build_image_comparison(tmp_path, monkeypatch):
    """After a build, a re-run skips the same file and rebuilds a different one."""
    containerfile = tmp_path / "Containerfile"
    containerfile.write_text("FROM ubuntu:24.04\n")
    other = tmp_path / "Other"
    other.write_text("FROM alpine:3\n")
    output = tmp_path / "out" / "img.sqsh"
    monkeypatch.setattr(
        "faberon.image._get_builder", lambda: (["podman"], "podman", {})
    )
    monkeypatch.setattr("faberon.image.shutil.which", lambda cmd: "/usr/bin/enroot")

    def fake_run(args, **kwargs):
        if args[:2] == ["enroot", "import"]:
            Path(args[args.index("-o") + 1]).touch()
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr("faberon.image.subprocess.run", fake_run)
    build_image(containerfile, output)
    assert image_is_current(containerfile, output)
    assert not image_is_current(other, output)


def test_sync_in_image_locked_sync(tmp_path, monkeypatch):
    """The sync runs inside the image with the snapshot at the repo path."""
    snapshot = tmp_path / "snap"
    snapshot.mkdir()
    (snapshot / "uv.lock").write_text("version = 1\n")
    image = tmp_path / "img.sqsh"
    image.touch()
    repo = tmp_path / "repo"
    calls = []

    def fake_run(args, **kwargs):
        calls.append(list(args))
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr("faberon.image.subprocess.run", fake_run)
    monkeypatch.setattr(
        "faberon.image._create_rootfs", lambda name, img, env: tmp_path / name
    )
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))

    sync_in_image(snapshot, repo, image, {})

    start = next(a for a in calls if a[:2] == ["enroot", "start"])
    cache = tmp_path / "cache" / "uv"
    assert f"{cache}:{cache}" in start
    script = start[-1]
    assert "uv sync --locked --no-build --no-install-project --link-mode=copy" in script
    assert f"--python {config.job_python()}" in script
    assert f"cd {repo}" in script
    # The build container is removed afterwards.
    assert [a for a in calls if a[:2] == ["enroot", "remove"]]


def test_sync_in_image_no_lock(tmp_path, monkeypatch):
    """A make/cargo repo (no uv.lock) never starts a container."""
    snapshot = tmp_path / "snap"
    snapshot.mkdir()
    calls = []
    monkeypatch.setattr(
        "faberon.image.subprocess.run",
        lambda args, **kwargs: calls.append(list(args)),
    )
    sync_in_image(snapshot, tmp_path / "repo", tmp_path / "img.sqsh", {})
    assert calls == []


def test_sync_in_image_failure(tmp_path, monkeypatch):
    """A failed sync surfaces uv's error and still removes the container."""
    snapshot = tmp_path / "snap"
    snapshot.mkdir()
    (snapshot / "uv.lock").write_text("version = 1\n")
    image = tmp_path / "img.sqsh"
    image.touch()
    calls = []

    def fake_run(args, **kwargs):
        calls.append(list(args))
        return subprocess.CompletedProcess(args, 1, "", "resolution failed")

    monkeypatch.setattr("faberon.image.subprocess.run", fake_run)
    monkeypatch.setattr(
        "faberon.image._create_rootfs", lambda name, img, env: tmp_path / name
    )
    with pytest.raises(RuntimeError, match="uv sync failed"):
        sync_in_image(snapshot, tmp_path / "repo", image, {})
    assert [a for a in calls if a[:2] == ["enroot", "remove"]]


def test_as_uri():
    """Bare references get docker://; schemes pass through unchanged."""
    assert _as_uri("ubuntu:24.04") == "docker://ubuntu:24.04"
    assert (
        _as_uri("ghcr.io/astral-sh/uv:latest") == "docker://ghcr.io/astral-sh/uv:latest"
    )
    assert _as_uri("docker://alpine:3") == "docker://alpine:3"


class _Recorder:
    """A subprocess.run stand-in: records argv and fakes enroot's artifacts
    (the import's squashfs, the create's extracted rootfs)."""

    def __init__(
        self,
        data_path: Path,
        fail_on: str | None = None,
        create_artifacts: bool = True,
    ):
        self.argv: list[list[str]] = []
        self.kwargs: list[dict] = []
        self.fail_on = fail_on
        self.create_artifacts = create_artifacts
        self.data_path = data_path

    def __call__(self, args, **kwargs):
        self.argv.append(list(args))
        self.kwargs.append(kwargs)
        rc = 1 if self.fail_on is not None and self.fail_on in args else 0
        if rc == 0 and self.create_artifacts and args[0] == "enroot":
            if args[1] == "import":
                out = Path(args[args.index("-o") + 1])
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_text("sqsh")
            elif args[1] == "create":
                name = args[args.index("-n") + 1]
                (self.data_path / name).mkdir(parents=True, exist_ok=True)
        return subprocess.CompletedProcess(args, rc, "", "boom" if rc else "")


def _enroot_paths(recorder: _Recorder) -> list[str]:
    """The enroot subcommands in call order (import/create/start/export/remove)."""
    return [args[1] for args in recorder.argv if args[0] == "enroot"]


def test_enroot_build_sequence(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """The reference cycle: import base, create, two RUN steps, export, cleanup."""
    data_path = tmp_path / "enroot-data"
    recorder = _Recorder(data_path)
    monkeypatch.setattr(subprocess, "run", recorder)
    monkeypatch.setenv("ENROOT_DATA_PATH", str(data_path))
    replaced: list[tuple[str, str]] = []
    monkeypatch.setattr("os.replace", lambda src, dst: replaced.append((src, dst)))
    output = tmp_path / "out" / "faberon.sqsh"

    _enroot_build(_containerfile(tmp_path), output, {})

    subcommands = _enroot_paths(recorder)
    assert subcommands == ["import", "create", "start", "start", "export", "remove"]

    starts = [a for a in recorder.argv if a[1] == "start"]
    assert all("--root" in a and "-w" in a for a in starts)
    assert "apt-get update" in starts[0][-1]
    assert "releases/download/0.13.13" in starts[1][-1]
    assert "cp /tmp/uv-x86_64-unknown-linux-gnu/uv /usr/local/bin/uv" in starts[1][-1]

    # CUDA base images fire the NVIDIA hook via their baked env; the build
    # passes void to disable it on the login node (no nvidia-container-cli).
    start_envs = [
        k["env"] for a, k in zip(recorder.argv, recorder.kwargs) if a[1] == "start"
    ]
    assert all(e["NVIDIA_VISIBLE_DEVICES"] == "void" for e in start_envs)

    # The export renames atomically onto the output path.
    assert len(replaced) == 1
    assert str(replaced[0][1]) == str(output)
    # The temp export is gone, and the build container was force-removed.
    assert list(output.parent.glob("*.tmp")) == []
    removes = [a for a in recorder.argv if a[1] == "remove"]
    assert all("-f" in a for a in removes)


def test_enroot_import_must_produce_a_file(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """enroot can print [ERROR] and exit 0: a missing artifact fails here."""
    recorder = _Recorder(tmp_path / "enroot-data", create_artifacts=False)
    monkeypatch.setattr(subprocess, "run", recorder)
    monkeypatch.setenv("ENROOT_DATA_PATH", str(tmp_path / "enroot-data"))
    output = tmp_path / "out" / "faberon.sqsh"

    with pytest.raises(ImageBuildError, match="produced no image"):
        _enroot_build(_containerfile(tmp_path), output, {})
    assert not output.exists()


def test_enroot_create_must_extract(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """A create that extracts nothing fails before any mount happens."""
    recorder = _Recorder(tmp_path / "enroot-data")
    real_call = recorder.__call__

    def no_extract(args, **kwargs):
        # The import writes its sqsh; the create extracts nothing.
        if args[0] == "enroot" and args[1] == "create":
            recorder.argv.append(list(args))
            return subprocess.CompletedProcess(args, 0, "", "")
        return real_call(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", no_extract)
    monkeypatch.setenv("ENROOT_DATA_PATH", str(tmp_path / "enroot-data"))
    output = tmp_path / "out" / "faberon.sqsh"

    with pytest.raises(ImageBuildError, match="extracted nothing"):
        _enroot_build(_containerfile(tmp_path), output, {})


def test_enroot_build_failure_cleans_up(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """A failed step raises and still removes build containers and temp files."""
    recorder = _Recorder(tmp_path / "enroot-data", fail_on="import")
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
    found = _get_builder()
    assert found is not None
    argv, scheme, extra = found
    assert scheme == "enroot"
    assert argv == ["/usr/bin/enroot"]
    assert extra == {}


def test_build_image_needs_enroot(tmp_path, monkeypatch):
    """A docker/podman build needs enroot for the import: checked before building."""
    monkeypatch.setattr(
        "faberon.image._get_builder", lambda: (["podman"], "podman", {})
    )
    monkeypatch.setattr("faberon.image.shutil.which", lambda cmd: None)
    calls: list[list[str]] = []

    def fake_run(args, **kwargs):
        calls.append(list(args))
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr("faberon.image.subprocess.run", fake_run)

    with pytest.raises(ImageBuildError, match="enroot"):
        build_image(_containerfile(tmp_path), tmp_path / "out.sqsh")
    assert calls == []  # the long build never started


def test_build_image_uses_enroot_when_no_docker(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    """With only enroot available, build_image takes the cycle, not docker build."""
    monkeypatch.setattr(
        "faberon.image._get_builder", lambda: (["enroot"], "enroot", {})
    )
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
    message = _render_no_builder_message(tmp_path / "out.sqsh")
    assert "install enroot" in message
    assert "docker-archive://" in message

    monkeypatch.setattr(
        "shutil.which",
        lambda cmd: (
            "/usr/bin/dockerd-rootless.sh" if cmd == "dockerd-rootless.sh" else None
        ),
    )
    message = _render_no_builder_message(tmp_path / "out.sqsh")
    assert "dockerd-rootless.sh" in message
