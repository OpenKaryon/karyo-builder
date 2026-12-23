# SPDX-License-Identifier: GPL-3.0-or-later
"""Package-stage runner, invoked only inside the selected Debian-family container."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import re
import stat
import subprocess

if __package__:
    from .dependencies import discover
else:
    from dependencies import discover


def run(args, **kwargs):
    print("+ " + shlex.join(map(str, args)), flush=True)
    return subprocess.run(list(map(str, args)), check=True, **kwargs)


def write_conffiles(payload, control_dir):
    paths = sorted(
        "/" + path.relative_to(payload).as_posix()
        for path in (payload / "etc").rglob("*")
        if path.is_file() and not path.is_symlink()
    )
    if any("\n" in path or "\r" in path for path in paths):
        raise ValueError("Debian conffile paths must not contain line breaks")
    if paths:
        (control_dir / "conffiles").write_text("\n".join(paths) + "\n", encoding="utf-8")


def validate_target(text):
    """Reject a different base before configuring native packages."""
    release = {}
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        words = shlex.split(value)
        release[key] = words[0] if len(words) == 1 else ""
    identity = (release.get("ID"), release.get("VERSION_ID"), release.get("VERSION_CODENAME"))
    if identity not in {("debian", "13", "trixie"), ("ubuntu", "26.04", "resolute")}:
        raise RuntimeError("Package stage requires Debian 13 (trixie) or Ubuntu 26.04 (resolute)")
    return {key: release[key] for key in ("ID", "VERSION_ID", "VERSION_CODENAME")}


def claim_payload(payload, package_name, owners):
    """Reject colliding files or file/directory prefixes before publishing a set."""
    for path in sorted(payload.rglob("*")):
        relative = path.relative_to(payload).as_posix()
        directory = path.is_dir() and not path.is_symlink()
        if relative in owners:
            previous, was_directory = owners[relative]
            if not directory or not was_directory:
                raise ValueError(f"Package payload collision: {relative} ({previous}, {package_name})")
        else:
            owners[relative] = (package_name, directory)


def install_maintainer_scripts(metadata, source, control_dir):
    """Copy explicitly declared source-owned shell scripts; never execute them."""
    source = Path(source).resolve(strict=True)
    captured = []
    for role, relative in sorted(metadata.get("maintainer_scripts", {}).items()):
        if role not in {"preinst", "postinst", "prerm", "postrm"}:
            raise ValueError("Unexpected maintainer script role")
        if not isinstance(relative, str) or len(relative) > 256 or re.fullmatch(r"[A-Za-z0-9_./-]+", relative) is None:
            raise ValueError("Maintainer script must use a canonical source path")
        parts = relative.split("/")
        if any(part in {"", ".", ".."} for part in parts) or relative.startswith(("/", "-")) or Path(relative).is_absolute():
            raise ValueError("Maintainer script must stay inside the captured source")
        path = source
        for part in parts:
            path = path / part
            if path.is_symlink():
                raise ValueError("Maintainer script paths must not contain symlinks")
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 65536:
            raise ValueError("Maintainer scripts must be bounded single-link regular files")
        data = path.read_bytes()
        if len(data) > 65536 or not data.startswith(b"#!/bin/sh\n") or b"\0" in data or b"\r" in data:
            raise ValueError("Maintainer scripts must be bounded LF-only /bin/sh scripts")
        data.decode("utf-8")
        captured.append((role, relative, data))
    # Validate every selected input before mutating any control destination.
    records = []
    for role, relative, data in captured:
        destination = control_dir / role
        with destination.open("xb") as stream:
            stream.write(data)
        destination.chmod(0o755)
        records.append({"role": role, "source": relative, "sha256": hashlib.sha256(data).hexdigest(),
                        "bytes": len(data)})
    return records


def configure_command(source, build, build_only):
    # GNUInstallDirs otherwise resolves these relative to /usr in install rules.
    return ["cmake", "-S", source, "-B", build, "-G", "Ninja",
            "-DCMAKE_BUILD_TYPE=Release", "-DCMAKE_INSTALL_PREFIX=/usr",
            "-DCMAKE_INSTALL_LIBDIR=lib/x86_64-linux-gnu",
            "-DCMAKE_INSTALL_SYSCONFDIR=/etc", "-DCMAKE_INSTALL_LOCALSTATEDIR=/var",
            "-DBUILD_TESTING=OFF" if build_only else "-DBUILD_TESTING=ON"]


def build_package(recipe, source, build, output, architecture, owners):
    metadata = recipe["package"]
    payload = build / "debian" / metadata["name"]
    output.mkdir(parents=True, exist_ok=True)
    install_env = dict(os.environ, DESTDIR=str(payload))
    run(["cmake", "--install", build, "--component", recipe["build"]["component"]], env=install_env)
    # A development link may point to a library staged in another package.
    if not payload.exists() or not any(path.is_symlink() or path.is_file() for path in payload.rglob("*")):
        raise RuntimeError("The selected install component produced no files")
    claim_payload(payload, metadata["name"], owners)
    control_dir = payload / "DEBIAN"
    if control_dir.exists():
        raise RuntimeError("The CMake component must not supply Debian control files")
    control_dir.mkdir()
    write_conffiles(payload, control_dir)
    scripts = install_maintainer_scripts(metadata, source, control_dir)
    (output / "maintainer-scripts.json").write_text(json.dumps(scripts, indent=2) + "\n", encoding="utf-8")
    dependencies = list(dict.fromkeys(metadata["depends"] + discover(payload, build, metadata["name"])))
    (output / "dependencies.json").write_text(
        json.dumps(dependencies, indent=2) + "\n", encoding="utf-8")
    control = [
        f'Package: {metadata["name"]}', f'Version: {metadata["version"]}',
        f'Architecture: {architecture}', f'Section: {metadata["section"]}',
        "Priority: optional", f'Maintainer: {metadata["maintainer"]}',
        f'Description: {metadata["description"]}',
    ]
    if dependencies:
        control.append("Depends: " + ", ".join(dependencies))
    (control_dir / "control").write_text("\n".join(control) + "\n", encoding="utf-8")
    control_dir.chmod(0o755)
    (control_dir / "control").chmod(0o644)
    filename = f'{metadata["name"]}_{metadata["version"].replace(":", "%3a")}_{architecture}.deb'
    artifact = output / filename
    run(["dpkg-deb", "--build", "--root-owner-group", payload, artifact])
    run(["dpkg-deb", "--info", artifact])
    run(["dpkg-deb", "--contents", artifact])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--jobs", type=int, required=True)
    validation_options = parser.add_mutually_exclusive_group()
    validation_options.add_argument("--test-regex")
    validation_options.add_argument("--build-only", action="store_true")
    args = parser.parse_args()
    batch = Path("/input/recipes.json").is_file()
    recipes = json.loads(Path("/input/recipes.json" if batch else "/input/recipe.json").read_text(encoding="utf-8"))
    if not batch:
        recipes = [recipes]
    if not recipes or len({r["package"]["name"] for r in recipes}) != len(recipes):
        raise ValueError("A package set needs distinct package names")
    if len({r["build"]["directory"] for r in recipes}) != 1:
        raise ValueError("A package set needs one CMake source directory")
    distribution = validate_target(Path("/etc/os-release").read_text())
    Path("/output/distribution.json").write_text(json.dumps(distribution, indent=2) + "\n", encoding="utf-8")
    architecture = subprocess.check_output(["dpkg", "--print-architecture"], text=True).strip()
    for recipe in recipes:
        if architecture != recipe["package"]["architecture"]:
            raise RuntimeError("Package and container architectures differ")
        run(["dpkg", "--validate-version", recipe["package"]["version"]])
    staged_source = Path("/tmp/package-source")
    shutil.copytree("/source", staged_source, symlinks=True)
    source = (staged_source / recipes[0]["build"]["directory"]).resolve()
    if not source.is_relative_to(staged_source) or not (source / "CMakeLists.txt").is_file():
        raise ValueError("The selected build directory has no CMakeLists.txt")
    Path("/tmp/home").mkdir()
    build = Path("/tmp/build")
    run(configure_command(source, build, args.build_only))
    target_sets = [recipe["build"].get("targets") for recipe in recipes]
    selected_targets = []
    if any(target_sets):
        if not all(target_sets):
            raise ValueError("A package set must select explicit targets for every component or none")
        if not args.build_only and args.test_regex is None:
            raise ValueError("Explicit build targets require --test-regex or an explicit --build-only stage")
        selected_targets = list(dict.fromkeys(target for targets in target_sets for target in targets))
    run(["cmake", "--build", build, "--parallel", args.jobs,
         *(["--target", *selected_targets] if selected_targets else [])])
    if args.build_only:
        validation = {"ctest": "not-run", "ctest_scope": "none", "ctest_regex": None}
    else:
        tests = ["ctest", "--test-dir", build, "--no-tests=error", "--output-on-failure"]
        if args.test_regex is not None:
            tests.extend(["-R", args.test_regex])
        run(tests)
        validation = {"ctest": "passed", "ctest_scope": "all" if args.test_regex is None else "selected",
                      "ctest_regex": args.test_regex}
    Path("/output/validation.json").write_text(json.dumps(validation, indent=2) + "\n", encoding="utf-8")
    owners = {}
    for recipe in recipes:
        output = Path("/output") / recipe["package"]["name"] if batch else Path("/output")
        build_package(recipe, staged_source, build, output, architecture, owners)
    inventory = subprocess.check_output(
        ["dpkg-query", "-W", "-f", "${binary:Package}=${Version}\n"], text=True)
    Path("/output/environment.json").write_text(
        json.dumps(inventory.splitlines(), indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
