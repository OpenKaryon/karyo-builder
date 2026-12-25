# SPDX-License-Identifier: GPL-3.0-or-later
"""Prepare a checksummed unsigned repository, independently of signing/publication."""
from datetime import datetime, timezone
import json
from pathlib import Path
import uuid

from . import __version__
from .cli import command, discard_success, mount, open_exchange, run_container, sha256, share_inputs
from .native_repository import record_repository
from .native_temporary import directory as temporary_directory
from .repository_recipe import capture_recipe

# Part of the SDK image, see environments/repository-debian13.
RUNNER = "/usr/local/bin/karyo-apt-index"


def file_inventory(directory):
    rows = []
    for path in sorted(Path(directory).rglob("*"), key=lambda item: item.relative_to(directory).as_posix()):
        if path.is_symlink():
            raise ValueError("Repository artifacts must not contain symlinks")
        if path.is_file():
            rows.append({"file": path.relative_to(directory).as_posix(), "sha256": sha256(path),
                         "bytes": path.stat().st_size})
    return rows


def build_repository(args):
    image = json.loads(command(["docker", "image", "inspect", args.image]))[0]
    if image.get("Os") != "linux" or image.get("Architecture") != "amd64":
        raise ValueError("Repository generation needs a local Linux amd64 image")
    image_id = image["Id"]
    if not image_id.startswith("sha256:"):
        raise ValueError("An immutable SDK image identity is required")
    output = Path(args.output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    job = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
    staged = output / (".partial-repository-" + job)
    staged.mkdir()
    try:
        with temporary_directory("karyo-repository-") as temporary:
            inputs = temporary / "inputs"
            recipe, recipe_hash = capture_recipe(args.recipe, inputs)
            share_inputs(inputs)
            exchange = open_exchange(staged)
            invocation = ["docker", "run", "--rm", "--network=none", "--cpus=1", "--memory=768m",
                          "--pids-limit=128", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                          "--mount", mount(inputs, "/input"), "--mount", mount(exchange, "/output", readonly=False),
                          "--env", "LANG=C.UTF-8", "--env", "HOME=/tmp/home",
                          "--entrypoint", RUNNER, image_id]
            status = run_container(invocation, exchange, staged)
            if status:
                raise RuntimeError(f"Repository generation exited with status {status}; see build.log")
            record_repository(staged, {
                "builder_version": __version__, "image_id": image_id, "recipe_sha256": recipe_hash,
                "configuration": {key: value for key, value in recipe.items() if key != "inputs"},
                "inputs": recipe["inputs"]})
        final = output / ("karyo-repository-" + job)
        staged.rename(final)
    except BaseException:
        # An interruption after the final rename finds nothing staged: that result is complete.
        if staged.exists():
            failed = output / (".failed-repository-" + job)
            discard_success(staged)
            staged.rename(failed)
            print(f"Failed repository inputs/logs retained at {failed}")
        raise
    print(f"Unsigned repository and build record: {final}")
    return 0
