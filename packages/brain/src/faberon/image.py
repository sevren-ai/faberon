"""Build and register the Slurm job image.

The image is built once per deployment from docs/Containerfile (OCI build
with docker or podman), then converted with enroot into the squashfs the
cluster mounts. Jobs run with no network, so the toolchain belongs to the
Containerfile, not to install steps at job runtime.
"""

import os
import shutil
import subprocess
from pathlib import Path

from . import config

_IMAGE_TAG = "faberon-image:local"


class ImageBuildError(RuntimeError):
    """The build could not run here; the message carries the manual route."""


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
    return None


def _no_builder_message(output: Path) -> str:
    rootless = ""
    if shutil.which("dockerd-rootless.sh"):
        rootless = (
            "a rootless Docker daemon may work here: start it with "
            "`dockerd-rootless.sh &`, then re-run this command\n"
            "or, "
        )
    return (
        "no image builder found on this machine: docker has no running daemon "
        "and podman is not installed\n"
        f"{rootless}"
        "build on a machine that has one, copy the archive over, and import it:\n"
        "  there: podman build -t faberon-image:local -f docs/Containerfile docs/\n"
        "         podman save -o faberon-image.tar faberon-image:local\n"
        f"  here:  enroot import -o {output} docker-archive://faberon-image.tar"
    )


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
    if output.exists():
        output.unlink()
    result = subprocess.run(
        ["enroot", "import", "-o", str(output), f"{scheme}://{_IMAGE_TAG}"],
        env=env,
    )
    if result.returncode != 0:
        raise ImageBuildError("enroot import failed (see its output above)")


def register_in_config(output: Path) -> bool:
    """Write container_image into the config unless already set. True if written."""
    if config.load().get("container_image"):
        return False
    values = {key: value for key, value in config.load().items() if key != "env"}
    values["container_image"] = str(output)
    config.write(config.config_path(), values, dict(config.load().get("env", {})))
    return True
