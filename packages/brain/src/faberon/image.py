"""Build and register the Slurm job image.

The image is built once per deployment from a Containerfile packaged with
the brain (the lighter Containerfile.python by default;
Containerfile.python-cuda adds the CUDA toolkit), then converted with
enroot into the squashfs the cluster mounts. Jobs run with no network, so
the toolchain belongs to the Containerfile, not to install steps at job
runtime. Builders, in the order they are tried: docker with a
running daemon, rootless docker on the session socket, podman, and the
enroot cycle (create/start/export, user-space, no daemon at all).
"""

import hashlib
import os
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path

from . import config

_IMAGE_TAG = "faberon-image:local"


class ImageBuildError(RuntimeError):
    """The build could not run here; the message carries the manual route."""


def _get_packaged_containerfiles() -> Path:
    """The Containerfiles shipped inside the installed package."""
    return Path(__file__).resolve().parent / "containerfiles"


def _get_default_containerfile() -> Path:
    """The lighter reference Containerfile."""
    return _get_packaged_containerfiles() / "Containerfile.python"


def resolve_containerfile(value: str | Path) -> Path:
    """Resolve a --containerfile value: a bare name names a packaged file."""
    path = Path(value)
    packaged = _get_packaged_containerfiles() / path.name
    if path.parent == Path(".") and packaged.is_file():
        return packaged
    return path


def _get_builder() -> tuple[list[str], str, dict[str, str]] | None:
    """An available builder: its argv, enroot import scheme, and extra env."""
    docker = shutil.which("docker")
    if docker is not None:
        if subprocess.run([docker, "version"], capture_output=True).returncode == 0:
            return [docker], "dockerd", {}
        # Rootless docker: a user-owned daemon on the session socket.
        runtime_dir = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
        if (Path(runtime_dir) / "docker.sock").exists():
            extra = {"DOCKER_HOST": f"unix://{runtime_dir}/docker.sock"}
            env = {**os.environ, **extra}
            if (
                subprocess.run(
                    [docker, "version"], capture_output=True, env=env
                ).returncode
                == 0
            ):
                return [docker], "dockerd", extra
    podman = shutil.which("podman")
    if podman is not None:
        return [podman], "podman", {}
    # The enroot cycle needs no daemon and no root: the only builder that
    # works on a bare cluster login node.
    enroot = shutil.which("enroot")
    if enroot is not None:
        return [enroot], "enroot", {}
    return None


def _render_no_builder_message(output: Path) -> str:
    hints = []
    if shutil.which("dockerd-rootless.sh"):
        hints.append(
            "start a rootless Docker daemon with `dockerd-rootless.sh &`, "
            "then re-run this command"
        )
    if not shutil.which("enroot"):
        hints.append(
            "install enroot for the cluster-native build (no docker or podman needed)"
        )
    hint = ("or, " + "\nor, ".join(hints) + "\n") if hints else ""
    return (
        "no image builder found on this machine: docker has no running daemon "
        "and podman is not installed\n"
        f"{hint}"
        "build on a machine that has one, copy the archive over, and import it:\n"
        "  there: podman build -t faberon-image:local \\\n"
        f"           -f {_get_default_containerfile()} "
        f"{_get_default_containerfile().parent} && \\\n"
        "         podman save -o faberon-image.tar faberon-image:local\n"
        f"  here:  enroot import -o {output} docker-archive://faberon-image.tar"
    )


def _parse_containerfile(containerfile: Path) -> tuple[str, list[str]]:
    """The FROM image and RUN commands of a Containerfile.

    Supports the subset the enroot builder can reproduce: FROM and RUN.
    Backslash line continuations are joined.
    """
    from_image = ""
    runs: list[str] = []
    logical: list[str] = []
    pending = ""
    for raw in containerfile.read_text().splitlines():
        stripped = raw.strip()
        # Drop comment lines first
        if stripped.startswith("#"):
            continue
        # strip collapses the leading indent of continuation lines.
        line = pending + stripped
        if line.endswith("\\"):
            # rstrip drops any space before the backslash; the join adds one.
            pending = line[:-1].rstrip() + " "
            continue
        logical.append(line)
        pending = ""
    if pending:
        logical.append(pending)
    for line in logical:
        line = line.strip()
        if not line:
            continue
        head, _, rest = line.partition(" ")
        head = head.upper()
        rest = rest.strip()
        if head == "FROM":
            if from_image:
                raise ImageBuildError(
                    "the enroot builder supports one FROM stage; "
                    "use docker or podman for multi-stage Containerfiles"
                )
            tokens = rest.split()
            if tokens[0].startswith("--platform="):
                tokens = tokens[1:]
            from_image = tokens[0]  # drop a trailing "AS name"
        elif head == "RUN":
            if rest.startswith("["):
                raise ImageBuildError(
                    "the enroot builder supports shell-form RUN only; "
                    "use docker or podman for the exec form"
                )
            runs.append(rest)
        else:
            raise ImageBuildError(
                f"the enroot builder does not support {head}: "
                "use docker or podman for the full Containerfile"
            )
    if not from_image:
        raise ImageBuildError(f"no FROM line in {containerfile}")
    return from_image, runs


def _as_uri(ref: str) -> str:
    """A docker:// URI for an image reference without a scheme."""
    return ref if "://" in ref else f"docker://{ref}"


def _get_enroot_data_path() -> Path:
    """Where enroot create extracts containers (ENROOT_DATA_PATH or default)."""
    return Path(
        os.environ.get("ENROOT_DATA_PATH", Path.home() / ".local" / "share" / "enroot")
    )


def _enroot(args: list[str], env: dict[str, str]) -> None:
    """One enroot command; nonzero exit raises ImageBuildError with its log."""
    result = subprocess.run(["enroot", *args], env=env, capture_output=True, text=True)
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        raise ImageBuildError(f"enroot {args[0]} failed:\n{detail}")


def _import_sqsh(uri: str, out: Path, env: dict[str, str]) -> None:
    """enroot import plus an artifact check: enroot can print [ERROR] and
    still exit 0, so a missing or empty squashfs must fail here, not at the
    mount three steps later."""
    _enroot(["import", "-o", str(out), uri], env)
    if not out.is_file() or out.stat().st_size == 0:
        raise ImageBuildError(
            f"enroot import produced no image at {out} for {uri} (see its output above)"
        )


def _create_rootfs(name: str, sqsh: Path, env: dict[str, str]) -> Path:
    """enroot create plus an extraction check; returns the rootfs directory."""
    _enroot(["create", "-n", name, str(sqsh)], env)
    rootfs = _get_enroot_data_path() / name
    if not rootfs.is_dir():
        raise ImageBuildError(
            f"enroot create extracted nothing for {name} from {sqsh} "
            "(see its output above)"
        )
    return rootfs


def _check_enroot_supports_digests(from_image: str, env: dict[str, str]) -> None:
    """Digest-pinned base images need enroot 4.0.0 or newer to import."""
    if "@sha256:" not in from_image:
        return
    result = subprocess.run(
        ["enroot", "version"], capture_output=True, text=True, env=env
    )
    version = result.stdout.strip()
    major = version.split(".", 1)[0]
    if not major.isdigit() or int(major) < 4:
        raise ImageBuildError(
            "the Containerfile pins its base image by digest, which enroot "
            f"imports only since 4.0.0; found {version or 'unknown'}. "
            "Upgrade enroot, or build with docker or podman."
        )


def _enroot_build(containerfile: Path, output: Path, env: dict[str, str]) -> None:
    """Build with the enroot cycle: import, writable container, RUN, export.

    Needs no docker or podman: create/start/export run user-space, and the
    login node's egress covers package installs inside the started container
    (enroot uses the host network there).
    """
    from_image, runs = _parse_containerfile(containerfile)
    _check_enroot_supports_digests(from_image, env)
    env = dict(env)
    env["NVIDIA_VISIBLE_DEVICES"] = "void"
    output.parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="faberon-image-"))
    build_name = f"faberon-build-{uuid.uuid4().hex[:8]}"
    # Export to a temp name, then rename: a job submitted mid-rebuild must
    # never see a missing or partial image on the shared filesystem.
    fd, tmp = tempfile.mkstemp(dir=output.parent, prefix=".image-", suffix=".tmp")
    os.close(fd)
    # enroot export -o refuses to overwrite an existing file; the unique name
    # is reserved, the placeholder is not needed.
    Path(tmp).unlink()
    try:
        base = work / "base.sqsh"
        _import_sqsh(_as_uri(from_image), base, env)
        _create_rootfs(build_name, base, env)
        for run in runs:
            _enroot(["start", "--root", "-w", build_name, "sh", "-c", run], env)
        _enroot(["export", "-o", tmp, build_name], env)
        os.replace(tmp, output)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    finally:
        subprocess.run(
            ["enroot", "remove", "-f", build_name], capture_output=True, env=env
        )
        shutil.rmtree(work, ignore_errors=True)


def _get_hash_path(output: Path) -> Path:
    """The file recording which Containerfile built the image."""
    return output.with_name(output.name + ".containerfile.sha256")


def _hash_file(file: Path) -> str:
    return hashlib.sha256(file.read_bytes()).hexdigest()


def _write_file_hash(containerfile: Path, output: Path) -> None:
    """Record the Containerfile's hash next to the image it just built."""
    output.parent.mkdir(parents=True, exist_ok=True)
    _get_hash_path(output).write_text(_hash_file(containerfile))


def image_is_current(containerfile: Path, output: Path) -> bool:
    """The squashfs exists and was built from this exact Containerfile."""
    if not output.is_file():
        return False
    recorded = _get_hash_path(output)
    if not recorded.is_file():
        return False
    return recorded.read_text() == _hash_file(containerfile)


def build_image(containerfile: Path, output: Path) -> None:
    """Build the OCI image and import it as the enroot squashfs at output."""
    if not containerfile.is_file():
        raise ImageBuildError(
            f"no {containerfile}: run from the repo checkout, or pass --containerfile"
        )
    found = _get_builder()
    if found is None:
        raise ImageBuildError(_render_no_builder_message(output))
    builder, scheme, extra = found
    env = dict(os.environ)
    env.update(extra)
    # User-space installs (GNU parallel lives here on some clusters).
    env["PATH"] = f"{Path.home()}/.local/bin:{env['PATH']}"
    if scheme == "enroot":
        # No daemon anywhere: import, writable container, RUN, export.
        _enroot_build(containerfile, output, env)
    else:
        # The squashfs import after the build needs enroot
        if shutil.which("enroot") is None:
            raise ImageBuildError(
                f"no enroot on this machine: the squashfs import after the "
                f"{builder[0]} build needs it. Install enroot "
                "(docs/install.md) or build with the enroot backend, which "
                "needs no docker or podman."
            )
        build = subprocess.run(
            [
                *builder,
                "build",
                "-t",
                _IMAGE_TAG,
                "-f",
                str(containerfile),
                str(containerfile.parent),
            ],
            env=env,
        )
        if build.returncode != 0:
            raise ImageBuildError(f"{builder[0]} build failed (see its output above)")
        output.parent.mkdir(parents=True, exist_ok=True)
        # Import to a temp name, then rename: a job submitted mid-rebuild must
        # never see a missing or partial image on the shared filesystem.
        fd, tmp = tempfile.mkstemp(dir=output.parent, prefix=".image-", suffix=".tmp")
        os.close(fd)
        # enroot import -o refuses to overwrite an existing file; the unique name
        # is reserved, the placeholder is not needed.
        Path(tmp).unlink()
        try:
            result = subprocess.run(
                ["enroot", "import", "-o", tmp, f"{scheme}://{_IMAGE_TAG}"],
                env=env,
            )
            if result.returncode != 0:
                raise ImageBuildError("enroot import failed (see its output above)")
            os.replace(tmp, output)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
    _write_file_hash(containerfile, output)
    _get_python_version_path(output).unlink(missing_ok=True)


_VERSION_PROBE = "import sys; print(f'{sys.version_info[0]}.{sys.version_info[1]}')"


def _get_python_version_path(image: Path) -> Path:
    """The file caching the image's probed Python version."""
    return image.with_name(image.name + ".python-version")


def _get_image_python_version(image: Path, job_python: str, env: dict[str, str]) -> str:
    """The image's Python major.minor, probed once and cached next to the image."""
    version_file = _get_python_version_path(image)
    if version_file.is_file():
        return version_file.read_text().strip()
    result = subprocess.run(
        ["enroot", "start", str(image), job_python, "-c", _VERSION_PROBE],
        capture_output=True,
        text=True,
        env={**env, "NVIDIA_VISIBLE_DEVICES": "void"},
    )
    version = result.stdout.strip()
    if result.returncode != 0 or not version:
        detail = result.stderr.strip() or "no interpreter output"
        raise RuntimeError(
            f"no usable interpreter at {job_python} in the job image {image}: {detail}"
        )
    version_file.write_text(version + "\n")
    return version


def check_job_interpreter(job_python: str, image: Path, env: dict[str, str]) -> None:
    """Fail loudly when the login node's interpreter does not match the image's.

    The submit-time sync creates the venv with the login node's interpreter;
    the job runs it with the image's. A version mismatch yields a broken venv
    with no other warning.
    """
    result = subprocess.run(
        [job_python, "-c", _VERSION_PROBE], capture_output=True, text=True
    )
    host = result.stdout.strip()
    if result.returncode != 0 or not host:
        raise RuntimeError(
            f"job_python {job_python} is not usable on the login node: "
            f"{result.stderr.strip() or 'no interpreter output'}"
        )
    image_version = _get_image_python_version(image, job_python, env)
    if host != image_version:
        raise RuntimeError(
            f"job_python {job_python} is Python {host} on the login node but "
            f"{image_version} in {image.name}: the synced environment would "
            "not match the job interpreter. Set job_python to an interpreter "
            "at the same version on both sides."
        )


def register_in_config() -> bool:
    """Write container_image into the config unless already set. True if written."""
    cfg = config.load()
    if cfg.get("container_image"):
        return False
    values = {key: value for key, value in cfg.items() if key != "env"}
    values["container_image"] = config.DEFAULT_CONTAINER_IMAGE
    config.write(config.config_path(), values, dict(cfg.get("env", {})))
    return True
