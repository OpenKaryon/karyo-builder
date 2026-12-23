# SPDX-License-Identifier: GPL-3.0-or-later
"""Create unsigned APT indexes with native reprepro; never install input packages."""
from email.parser import Parser
import hashlib
import json
from pathlib import Path
import platform
import subprocess


def run(*args):
    result = subprocess.run(list(map(str, args)), capture_output=True, text=True)
    if result.stdout:
        print(result.stdout, end="", flush=True)
    if result.stderr:
        print(result.stderr, end="", flush=True)
    result.check_returncode()
    return result.stdout


def open_directories(root):
    """Let the collecting host user, who may have another UID, remove this tree."""
    for path in (root, *root.rglob("*")):
        if path.is_dir() and not path.is_symlink():
            path.chmod(0o777)


def generate(output):
    spec = json.loads(Path("/input/repository-recipe.json").read_text())
    release = platform.freedesktop_os_release()
    if (release.get("ID"), release.get("VERSION_ID"), release.get("VERSION_CODENAME")) != ("debian", "13", "trixie"):
        raise ValueError("Repository generation requires a native Debian 13 SDK")
    if run("dpkg", "--print-architecture").strip() != "amd64":
        raise ValueError("Repository generation requires an amd64 SDK")
    Path("/tmp/home").mkdir(exist_ok=True)
    inputs = Path("/input")
    for item in spec["inputs"]:
        path = inputs / item["file"]
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if digest != item["sha256"] or path.stat().st_size != item["bytes"]:
            raise ValueError("Captured repository input changed")
    foreign = spec.get("foreign_architectures", [])
    if not isinstance(foreign, list) or any(value != "i386" for value in foreign) or len(foreign) > 1:
        raise ValueError("Unsupported foreign package architectures")
    targets = ["amd64", *foreign]
    identities, versions, controls = set(), {}, []
    for item in spec["inputs"]:
        if not item["file"].endswith(".deb"):
            continue
        control = Parser().parsestr(run("dpkg-deb", "--field", inputs / item["file"]))
        name, version, arch = (control.get(field) for field in ("Package", "Version", "Architecture"))
        if not name or not version or arch not in (*targets, "all"):
            raise ValueError("Unexpected binary package identity or architecture")
        if (name, arch) in identities:
            raise ValueError("A repository snapshot selects one binary per package/architecture")
        if name in versions and versions[name] != version:
            raise ValueError("Coexisting architectures must select the same package version")
        identities.add((name, arch))
        versions[name] = version
        controls.append({**item, "package": name, "version": version, "architecture": arch})
    work = Path("/tmp/repository-work")
    config = work / "conf"
    config.mkdir(parents=True)
    output.mkdir()
    architectures = " ".join(targets + (["source"] if any(i["file"].endswith(".dsc") for i in spec["inputs"]) else []))
    values = {"Origin": spec["origin"], "Label": spec["label"], "Suite": spec["codename"],
              "Codename": spec["codename"], "Architectures": architectures,
              "Components": spec["component"], "Description": "Karyo package snapshot"}
    if spec["validity"]["kind"] == "rolling":
        values["ValidFor"] = str(spec["validity"]["days"]) + "d"
    (config / "distributions").write_text("".join(f"{key}: {value}\n" for key, value in values.items()))

    def repository(*args):
        return run("reprepro", "--basedir", work, "--outdir", output, *args)

    for item in spec["inputs"]:
        suffix = Path(item["file"]).suffix
        if suffix in (".deb", ".dsc"):
            repository("--export=never", "includedeb" if suffix == ".deb" else "includedsc",
                       spec["codename"], inputs / item["file"])
    repository("export", spec["codename"])
    repository("check", spec["codename"])
    repository("checkpool")
    environment = {"distribution": {key: release[key] for key in ("ID", "VERSION_ID", "VERSION_CODENAME")},
                   "reprepro": run("reprepro", "--version").strip(),
                   "packages": sorted(run("dpkg-query", "-W", "-f=${binary:Package}=${Version}\n").splitlines())}
    Path("/output/environment.json").write_text(json.dumps(environment, indent=2) + "\n")
    Path("/output/binary-inputs.json").write_text(json.dumps(controls, indent=2) + "\n")


def main(output=Path("/output/repository")):
    try:
        generate(output)
    finally:
        open_directories(output)


if __name__ == "__main__":
    main()
