# SPDX-License-Identifier: GPL-3.0-or-later
"""Version 1 of the native Debian package-stage input contract."""
import json
import re
from pathlib import Path

PACKAGE_NAME = r"[a-z0-9][a-z0-9+.-]+"
# A colon needs a numeric epoch, and a trailing hyphen leaves an empty revision.
VERSION = r"(?:[0-9]+:[0-9][A-Za-z0-9.+:~-]*|[0-9][A-Za-z0-9.+~-]*)(?<!-)"
# Obsolete or omitted operators remain accepted because dpkg only warns about them.
RELATION = re.compile(
    rf"{PACKAGE_NAME}(?::[a-z0-9][a-z0-9-]*)?"
    rf"(?:[ \t]*\([ \t]*(?P<operator><<|<=|>=|>>|[<>=])?[ \t]*{VERSION}[ \t]*\))?")


def unique(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError(f"Duplicate package recipe field: {key}")
        value[key] = item
    return value


def fields(value, expected, location):
    if not isinstance(value, dict) or set(value) != set(expected):
        raise ValueError(f"{location} must contain exactly: {', '.join(expected)}")


def text(value, location):
    if not isinstance(value, str) or not value.strip() or any(
        character in value for character in "\r\n\0"
    ):
        raise ValueError(f"{location} must be non-empty text on one line")
    return value


def relation(value, field):
    """Check binary control syntax, including comma-separated entries."""
    location = f"package.{field} entry"
    text(value, location)
    for clause in value.split(","):
        choices = clause.split("|")
        if len(choices) > 1 and field in {"breaks", "conflicts", "provides", "replaces"}:
            raise ValueError(f"{location} cannot contain alternatives")
        for choice in choices:
            match = RELATION.fullmatch(choice.strip(" \t"))
            if not match:
                raise ValueError(f"{location} is not a valid Debian package relationship")
            if field == "provides" and "(" in choice and match["operator"] != "=":
                raise ValueError(f"{location} requires an exact version")


def load_recipe(path):
    path = Path(path).resolve(strict=True)
    return parse_recipe(path.read_bytes(), path.parent)


def parse_recipe(data, directory):
    """Validate an already captured UTF-8 recipe against its original directory."""
    recipe = json.loads(data.decode("utf-8"), object_pairs_hook=unique)
    fields(recipe, ("schema", "source", "package", "build"), "recipe")
    if type(recipe["schema"]) is not int or recipe["schema"] != 1:
        raise ValueError("Only package recipe schema 1 is supported")
    source = recipe["source"]
    if isinstance(source, dict):
        source.setdefault("revision", "HEAD")
    fields(source, ("path", "revision"), "source")
    text(source["path"], "source.path")
    text(source["revision"], "source.revision")
    source["path"] = str((Path(directory) / source["path"]).resolve())
    validate_package(recipe["package"])
    build_fields = ["directory", "component"]
    if isinstance(recipe["build"], dict) and "targets" in recipe["build"]:
        build_fields.append("targets")
    fields(recipe["build"], build_fields, "build")
    if "targets" in recipe["build"]:
        targets = recipe["build"]["targets"]
        if (not isinstance(targets, list) or not targets
                or any(not isinstance(target, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:+-]*", target) for target in targets)
                or len(set(targets)) != len(targets)):
            raise ValueError("build.targets must be a non-empty distinct list of literal CMake target names")
    directory = text(recipe["build"]["directory"], "build.directory")
    if directory.startswith(("/", "\\")) or "\\" in directory or ":" in directory or ".." in directory.split("/"):
        raise ValueError("build.directory must remain inside the source tree")
    text(recipe["build"]["component"], "build.component")
    return recipe


def validate_package(package, *, allow_scripts=True, relationships=()):
    """Share control-field validation without enabling vendor install hooks."""
    package_fields = ["name", "version", "architecture", "maintainer", "description", "section", "depends"]
    for relationship in relationships:
        if isinstance(package, dict) and relationship in package:
            package_fields.append(relationship)
    if allow_scripts and isinstance(package, dict) and "maintainer_scripts" in package:
        package_fields.append("maintainer_scripts")
    fields(package, package_fields, "package")
    scripts = package.get("maintainer_scripts", {})
    if not isinstance(scripts, dict) or set(scripts) - {"preinst", "postinst", "prerm", "postrm"}:
        raise ValueError("Only the four Debian maintainer script roles are supported")
    for role, script in scripts.items():
        text(script, f"package.maintainer_scripts.{role}")
        if (len(script) > 256 or re.fullmatch(r"[A-Za-z0-9_./-]+", script) is None
                or any(part in {"", ".", ".."} for part in script.split("/"))
                or script.startswith(("/", "-"))):
            raise ValueError("Maintainer scripts must use canonical paths inside the captured Git source")
    for key in ("name", "version", "architecture", "maintainer", "description", "section"):
        text(package[key], f"package.{key}")
    if not re.fullmatch(PACKAGE_NAME, package["name"]):
        raise ValueError("Invalid Debian package name")
    if not re.fullmatch(VERSION, package["version"]):
        raise ValueError("Invalid Debian package version")
    if package["architecture"] != "amd64":
        raise ValueError("The first package stage supports amd64")
    if not re.fullmatch(r"[a-z0-9][a-z0-9+./-]*", package["section"]):
        raise ValueError("Invalid Debian section")
    if not isinstance(package["depends"], list):
        raise ValueError("package.depends must be a list")
    for dependency in package["depends"]:
        relation(dependency, "depends")
    for relationship in relationships:
        if relationship in package:
            if not isinstance(package[relationship], list):
                raise ValueError("package." + relationship + " must be a list")
            for entry in package[relationship]:
                relation(entry, relationship)
