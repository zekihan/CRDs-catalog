#!/usr/bin/env python3
"""Export JSON schemas for every CRD installed in a cluster.

Writes <group>/<kind>_<version>.json for each served CRD version and removes
schema directories the cluster no longer has. Review with git diff, then commit.
Requires PyYAML and jsonschema, plus kubectl unless using --input.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import jsonschema

ROOT = Path(__file__).resolve().parents[1]
CONVERTER = ROOT / "Utilities/openapi2jsonschema.py"
DNS1035_LABEL = re.compile(r"[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?")
# Validate the structure without checking RE2 patterns against Python's regex syntax.
META = jsonschema.Draft4Validator(jsonschema.Draft4Validator.META_SCHEMA)


def schema_dirs(root):
    """Top-level API group directories; every CRD group contains a dot."""
    return {path for path in root.iterdir()
            if path.is_dir() and not path.name.startswith(".") and "." in path.name}


def expected_schemas(snapshot):
    metadata = snapshot.get("metadata") or {}
    if metadata.get("continue") or metadata.get("remainingItemCount"):
        raise RuntimeError("Incomplete CRD list. Supply a snapshot containing all pages.")
    items = snapshot.get("items", [])
    if not items:
        raise RuntimeError("Cluster returned no CRDs; refusing an empty export.")
    expected, clean = set(), []
    for item in items:
        spec = item["spec"]
        group, kind = spec["group"], spec["names"]["kind"]
        declared = spec.get("versions")
        if not isinstance(declared, list) or not declared:
            raise RuntimeError(f"Missing CRD versions: {group}/{kind}")
        versions = []
        for version in declared:
            served = version.get("served", True)
            if served is True:
                versions.append(version)
            elif served is not False:
                raise RuntimeError(f"Invalid served flag: {group}/{kind}/{version['name']}")
        if not versions:
            continue
        if (not re.fullmatch(r"[a-z0-9.-]+", group) or "." not in group
                or group in (".", "..")):
            raise RuntimeError(f"Unsafe group: {group}")
        if not DNS1035_LABEL.fullmatch(kind.lower()):
            raise RuntimeError(f"Unsafe kind: {kind}")
        for version in versions:
            name = version["name"]
            if not DNS1035_LABEL.fullmatch(name):
                raise RuntimeError(f"Unsafe version: {name}")
            if "openAPIV3Schema" not in version.get("schema", {}):
                raise RuntimeError(f"Missing schema: {group}/{kind}/{name}")
            filename = f"{group}_{kind}_{name}.json".lower()
            if filename in expected:
                raise RuntimeError(f"Duplicate schema: {filename}")
            expected.add(filename)
        clean.append({"apiVersion": item["apiVersion"],
                      "kind": "CustomResourceDefinition",
                      "spec": {**spec, "versions": versions}})
    if not expected:
        raise RuntimeError("No served CRD versions. Refusing an empty export.")
    return expected, {"items": clean}


def convert(snapshot, workdir):
    expected, clean = expected_schemas(snapshot)
    source = workdir / "crds.json"
    source.write_text(json.dumps(clean, sort_keys=True))
    converted = workdir / "converted"
    converted.mkdir()
    env = {key: value for key, value in os.environ.items()
           if key not in ("DENY_ROOT_ADDITIONAL_PROPERTIES", "DISABLE_SSL_CERT_VALIDATION")}
    env["FILENAME_FORMAT"] = "{fullgroup}_{kind}_{version}"
    subprocess.run([sys.executable, str(CONVERTER), str(source)],
                   cwd=converted, env=env, check=True, stdout=subprocess.DEVNULL)
    actual = {path.name for path in converted.iterdir()}
    if actual != expected:
        raise RuntimeError(f"Incomplete conversion: missing {sorted(expected - actual)}, "
                           f"extra {sorted(actual - expected)}")
    tree = workdir / "tree"
    for filename in sorted(expected):
        path = converted / filename
        schema = json.loads(path.read_text())
        if not schema or not META.is_valid(schema):
            raise RuntimeError(f"Invalid schema: {filename}")
        group, remainder = filename.split("_", 1)
        destination = tree / group / remainder
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, destination)
    return tree


def publish(tree, root):
    workspace = root / ".crds-refresh"
    try:
        workspace.mkdir(mode=0o700)
    except FileExistsError as error:
        raise RuntimeError(f"Refresh workspace already exists: {workspace}. "
                           "A refresh is running or needs recovery.") from error

    staged = workspace / "staged"
    originals = workspace / "originals"
    cleanup = True
    try:
        existing = schema_dirs(root)
        replacements = sorted(tree.iterdir())
        for directory in existing:
            if directory.is_symlink():
                raise RuntimeError(f"Refusing symlink schema directory: {directory}")
        for directory in replacements:
            destination = root / directory.name
            if destination not in existing and os.path.lexists(destination):
                raise RuntimeError(f"Refusing to overwrite schema destination: {destination}")

        staged.mkdir()
        originals.mkdir()
        for directory in replacements:
            shutil.copytree(directory, staged / directory.name)

        undo = []
        cleanup = False
        try:
            # A rename can take effect before Python delivers an interrupt.
            for directory in sorted(existing):
                backup = originals / directory.name
                undo.append((backup, directory))
                directory.rename(backup)
            for directory in replacements:
                replacement = staged / directory.name
                destination = root / directory.name
                undo.append((destination, replacement))
                replacement.rename(destination)
        except BaseException as error:
            failures = []
            for source, destination in reversed(undo):
                try:
                    if not source.exists() and destination.is_dir():
                        continue
                    source.rename(destination)
                except OSError as failure:
                    failures.append(str(failure))
            if failures:
                raise RuntimeError(f"Catalog rollback incomplete. Recover from {workspace}. "
                                   f"Failed moves: {', '.join(failures)}") from error
            cleanup = True
            raise
        cleanup = True
    finally:
        if cleanup:
            try:
                shutil.rmtree(workspace)
            except OSError as error:
                print(f"Could not clean up refresh workspace {workspace}: {error}", file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--context", help="kubectl context (default: current context)")
    parser.add_argument("--input", type=Path,
                        help="read `kubectl get crds -o json` output from a file instead")
    args = parser.parse_args()
    if args.input:
        snapshot = json.loads(args.input.read_text())
    else:
        command = ["kubectl", "--request-timeout=60s", "get", "crds", "-o", "json"]
        if args.context:
            command[1:1] = ["--context", args.context]
        snapshot = json.loads(subprocess.run(command, check=True, text=True,
                                             stdout=subprocess.PIPE).stdout)
    with tempfile.TemporaryDirectory(prefix="crds-catalog-") as directory:
        tree = convert(snapshot, Path(directory))
        count = sum(1 for _ in tree.glob("*/*.json"))
        publish(tree, ROOT)
    print(f"Wrote {count} schemas; review with git diff.")


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, subprocess.CalledProcessError, KeyError, ValueError) as error:
        sys.exit(f"Stopped: {error}")
