"""Build and register the Slurm job image.

The image is built once per deployment from a Containerfile under
docs/containerfiles/ (the lighter Containerfile.python by default;
Containerfile.python-cuda adds the CUDA toolkit), then converted with
enroot into the squashfs the cluster mounts. Jobs run with no network, so
the toolchain belongs to the Containerfile, not to install steps at job
runtime. Builders, in the order they are tried: docker with a
running daemon, rootless docker on the session socket, podman, and the
enroot cycle (create/start/export, user-space, no daemon at all).
"""

import os
import shlex
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path

from . import config

_IMAGE_TAG = "faberon-image:local"


class ImageBuildError(RuntimeError):
    """The build could not run here; the message carries the manual route."""


def default_containerfile() -> Path:
    """The lighter reference Containerfile"""
    return (
        Path(__file__).resolve().parents[4]
        / "docs"
        / "containerfiles"
        / "Containerfile.python"
    )


def _builder() -> tuple[list[str], str, dict[str, str]] | None:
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


def _no_builder_message(output: Path) -> str:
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
        "           -f docs/containerfiles/Containerfile.python docs/ && \\\n"
        "         podman save -o faberon-image.tar faberon-image:local\n"
        f"  here:  enroot import -o {output} docker-archive://faberon-image.tar"
    )


def _parse_containerfile(
    containerfile: Path,
) -> tuple[str, list[str], list[tuple[str, str, str]]]:
    """The FROM image, RUN commands, and COPY --from entries of a Containerfile.

    Supports the subset the enroot builder can reproduce: FROM, RUN, and
    COPY --from=<image> <src> <dst>. Backslash line continuations are joined.
    """
    from_image = ""
    runs: list[str] = []
    copies: list[tuple[str, str, str]] = []
    logical: list[str] = []
    pending = ""
    for raw in containerfile.read_text().splitlines():
        # strip collapses the leading indent of continuation lines.
        line = pending + raw.strip()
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
        if not line or line.startswith("#"):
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
            from_image = rest.split()[0]  # drop a trailing "AS name"
        elif head == "RUN":
            runs.append(rest)
        elif head == "COPY":
            if not rest.startswith("--from="):
                raise ImageBuildError(
                    "the enroot builder supports only COPY --from=<image>; "
                    "use docker or podman for other COPY forms"
                )
            src_image, _, paths = rest.partition(" ")
            src_image = src_image.removeprefix("--from=")
            parts = paths.split()
            if len(parts) != 2:
                raise ImageBuildError(f"cannot parse COPY line: {line!r}")
            copies.append((src_image, parts[0], parts[1]))
        else:
            raise ImageBuildError(
                f"the enroot builder does not support {head}: "
                "use docker or podman for the full Containerfile"
            )
    if not from_image:
        raise ImageBuildError(f"no FROM line in {containerfile}")
    return from_image, runs, copies


def _as_uri(ref: str) -> str:
    """A docker:// URI for an image reference without a scheme."""
    return ref if "://" in ref else f"docker://{ref}"


def _enroot_data_path() -> Path:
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
    rootfs = _enroot_data_path() / name
    if not rootfs.is_dir():
        raise ImageBuildError(
            f"enroot create extracted nothing for {name} from {sqsh} "
            "(see its output above)"
        )
    return rootfs


def _enroot_build(containerfile: Path, output: Path, env: dict[str, str]) -> None:
    """Build with the enroot cycle: import, writable container, RUN, export.

    Needs no docker or podman: create/start/export run user-space, and the
    login node's egress covers package installs inside the started container
    (enroot uses the host network there).
    """
    from_image, runs, copies = _parse_containerfile(containerfile)
    env = dict(env)
    env["NVIDIA_VISIBLE_DEVICES"] = "void"
    output.parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="faberon-image-"))
    build_name = f"faberon-build-{uuid.uuid4().hex[:8]}"
    src_names: list[str] = []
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
        for index, (src_image, src, dst) in enumerate(copies):
            src_name = f"{build_name}-src-{index}"
            src_names.append(src_name)
            src_sqsh = work / f"src-{index}.sqsh"
            _import_sqsh(_as_uri(src_image), src_sqsh, env)
            src_root = _create_rootfs(src_name, src_sqsh, env)
            parent = str(Path(dst).parent)
            copy = (
                f"mkdir -p {shlex.quote(parent)} && "
                f"cp -f {shlex.quote('/mnt' + src)} {shlex.quote(dst)}"
            )
            _enroot(
                [
                    "start",
                    "--root",
                    "-w",
                    "-m",
                    f"{src_root}:/mnt:ro",
                    build_name,
                    "sh",
                    "-c",
                    copy,
                ],
                env,
            )
        _enroot(["export", "-o", tmp, build_name], env)
        os.replace(tmp, output)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    finally:
        for name in [build_name, *src_names]:
            subprocess.run(
                ["enroot", "remove", "-f", name], capture_output=True, env=env
            )
        shutil.rmtree(work, ignore_errors=True)


def image_is_current(containerfile: Path, output: Path) -> bool:
    """The squashfs exists and is newer than the image definition."""
    return output.is_file() and output.stat().st_mtime >= containerfile.stat().st_mtime


def build_image(containerfile: Path, output: Path) -> None:
    """Build the OCI image and import it as the enroot squashfs at output."""
    if not containerfile.is_file():
        raise ImageBuildError(
            f"no {containerfile}: run from the repo checkout, or pass --containerfile"
        )
    found = _builder()
    if found is None:
        raise ImageBuildError(_no_builder_message(output))
    builder, scheme, extra = found
    env = dict(os.environ)
    env.update(extra)
    # User-space installs (GNU parallel lives here on some clusters).
    env["PATH"] = f"{Path.home()}/.local/bin:{env['PATH']}"
    if scheme == "enroot":
        # No daemon anywhere: import, writable container, RUN, export.
        _enroot_build(containerfile, output, env)
        return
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


def register_in_config(output: Path) -> bool:
    """Write container_image into the config unless already set. True if written."""
    if config.load().get("container_image"):
        return False
    values = {key: value for key, value in config.load().items() if key != "env"}
    values["container_image"] = str(output)
    config.write(config.config_path(), values, dict(config.load().get("env", {})))
    return True
