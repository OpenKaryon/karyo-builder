# SPDX-License-Identifier: GPL-3.0-or-later
"""Capture exact local Debian repository inputs, including source closures."""
import hashlib
import json
from pathlib import Path
import re

from .recipe import fields, text
from .architectures import foreign_architectures
from .source_recipe import source_headers
from .vendor_recipe import capture_file, unique


def capture_recipe(path, destination):
    path = Path(path).resolve(strict=True)
    raw = path.read_bytes()
    recipe = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    if not isinstance(recipe, dict):
        raise ValueError("Repository recipe must be an object")
    recipe.setdefault("validity", {"kind": "rolling", "days": 7})
    expected = ["validity", "schema", "codename", "component", "architecture", "origin", "label", "inputs"]
    if "foreign_architectures" in recipe:
        expected.append("foreign_architectures")
    fields(recipe, expected, "repository recipe")
    foreign_architectures(recipe)
    if type(recipe["schema"]) is not int or recipe["schema"] != 1:
        raise ValueError("Only repository recipe schema 1 is supported")
    if recipe["codename"] != "trixie" or recipe["architecture"] != "amd64":
        raise ValueError("The first repository stage targets trixie amd64")
    if not isinstance(recipe["component"], str) or not re.fullmatch(r"[a-z][a-z0-9-]*", recipe["component"]):
        raise ValueError("Repository component must be a simple archive name")
    for key in ("origin", "label"):
        text(recipe[key], "repository " + key)
    if not isinstance(recipe["inputs"], list) or not recipe["inputs"]:
        raise ValueError("Repository inputs must be a non-empty list")
    validity = recipe["validity"]
    if not isinstance(validity, dict) or validity.get("kind") not in ("rolling", "installation-media"):
        raise ValueError("Repository validity must explicitly select rolling or installation-media")
    if validity["kind"] == "rolling":
        fields(validity, ("kind", "days"), "rolling repository validity")
        if type(validity["days"]) is not int or not 1 <= validity["days"] <= 365:
            raise ValueError("Rolling repository validity must be between 1 and 365 days")
    else:
        fields(validity, ("kind",), "installation-media repository validity")
    destination = Path(destination)
    destination.mkdir()
    captured = {}
    for item in recipe["inputs"]:
        fields(item, ("path", "sha256"), "repository input")
        text(item["path"], "repository input path")
        if not isinstance(item["sha256"], str) or not re.fullmatch(r"[a-f0-9]{64}", item["sha256"]):
            raise ValueError("Each repository input requires a lowercase SHA256")
        source = path.parent / item["path"]
        name = source.name
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.+~_%\-]*", name) or name in captured:
            raise ValueError("Repository inputs need distinct canonical basenames")
        captured[name] = capture_file(source, destination / name, item["sha256"], limit=8 * 1024**3)
    used, identities = set(), set()
    for name, item in captured.items():
        if name.endswith(".deb"):
            used.add(name)
        elif name.endswith(".dsc"):
            if item["bytes"] > 4 * 1024**2:
                raise ValueError("Source control file is unexpectedly large")
            headers = source_headers((destination / name).read_bytes())
            for field in ("Source", "Version", "Checksums-Sha256"):
                if len(headers.get_all(field, [])) != 1:
                    raise ValueError("Source identity/checksum fields must appear exactly once")
            source, version = headers["Source"], headers["Version"]
            if not re.fullmatch(r"[a-z0-9][a-z0-9+.-]+", source) or not re.fullmatch(r"[0-9][A-Za-z0-9.+:~\-]*", version):
                raise ValueError("Invalid repository source identity")
            if source in identities:
                raise ValueError("A repository snapshot selects one version per source package")
            identities.add(source)
            referenced = set()
            for line in headers["Checksums-Sha256"].splitlines():
                if not line.strip():
                    continue
                parts = line.split()
                if len(parts) != 3:
                    raise ValueError("Invalid source archive checksum entry")
                digest, size, archive = parts
                actual = captured.get(archive)
                if (archive in referenced or archive.endswith((".deb", ".dsc")) or not size.isdecimal()
                        or actual is None or (digest, int(size)) != (actual["sha256"], actual["bytes"])):
                    raise ValueError("Source archives must match explicit captured names, sizes and hashes")
                referenced.add(archive)
            if not referenced:
                raise ValueError("A source control file requires its complete archive closure")
            used.update({name, *referenced})
    if used != set(captured):
        raise ValueError("Repository inputs must be Debian binaries or complete source closures")
    resolved = {key: value for key, value in recipe.items() if key != "inputs"}
    resolved["inputs"] = list(captured.values())
    (destination / "repository-recipe.json").write_text(json.dumps(resolved, indent=2) + "\n", encoding="utf-8")
    return resolved, hashlib.sha256(raw).hexdigest()
