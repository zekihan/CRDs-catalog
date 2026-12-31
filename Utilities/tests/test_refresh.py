import errno
import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import jsonschema

ROOT = Path(__file__).parents[2]
spec = importlib.util.spec_from_file_location("refresh", ROOT / "Utilities/refresh.py")
refresh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(refresh)


def crd(group, kind, versions, schema=None):
    schema = schema or {"type": "object", "properties": {"spec": {"type": "object"}}}
    return {"apiVersion": "apiextensions.k8s.io/v1", "kind": "CustomResourceDefinition",
            "metadata": {"name": f"{kind.lower()}s.{group}"},
            "spec": {"group": group, "names": {"kind": kind},
                     "versions": [{"name": v, "schema": {"openAPIV3Schema": schema}}
                                  for v in versions]}}


class RefreshTests(unittest.TestCase):
    def test_writes_group_layout_and_removes_stale_groups(self):
        schema = {"type": "object", "properties": {"spec": {"type": "object", "properties": {
            "properties": {"type": "array", "items": {"type": "string"}}}}}}
        snapshot = {"items": [crd("external-secrets.io", "SecretStore", ["v1", "v1beta1"], schema),
                              crd("traefik.io", "Middleware", ["v1alpha1"])]}
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as work:
            root = Path(directory)
            (root / "stale.example.com").mkdir()
            (root / "stale.example.com/old_v1.json").write_text("{}")
            (root / "external-secrets.io").mkdir()
            (root / "external-secrets.io/secretstore_v1.json").write_text("{}")
            (root / "Utilities").mkdir()
            (root / ".github").mkdir()
            tree = refresh.convert(snapshot, Path(work))
            refresh.publish(tree, root)
            files = sorted(str(p.relative_to(root)) for p in root.glob("*.*/*.json"))
            self.assertEqual(files, ["external-secrets.io/secretstore_v1.json",
                                     "external-secrets.io/secretstore_v1beta1.json",
                                     "traefik.io/middleware_v1alpha1.json"])
            self.assertTrue((root / "Utilities").is_dir())
            converted = json.loads((root / "external-secrets.io/secretstore_v1.json").read_text())
            jsonschema.Draft4Validator.check_schema(converted)
            jsonschema.validate({"spec": {"properties": ["a"]}}, converted)
            with self.assertRaises(jsonschema.ValidationError):
                jsonschema.validate({"spec": {"unknown": True}}, converted)

    def test_counts_only_published_schemas(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            settings = root / ".vscode/settings.json"
            settings.parent.mkdir()
            settings.write_text("{}")
            source = root / "input.json"
            source.write_text(json.dumps({"items": [crd("example.io", "Widget", ["v1", "v2"])]}))
            with patch.object(refresh, "ROOT", root), \
                    patch.object(sys, "argv", ["refresh.py", "--input", str(source)]), \
                    patch("builtins.print") as output:
                refresh.main()
            output.assert_called_once_with("Wrote 2 schemas; review with git diff.")
            self.assertEqual(settings.read_text(), "{}")

    def test_equivalent_snapshots_produce_identical_files(self):
        schema = {"type": "object", "properties": {
            "size": {"type": "integer", "minimum": 1},
            "modes": {"type": "array", "items": {"type": "string"}, "default": ["z", "a"]},
        }}
        items = [crd("example.io", "Widget", ["v2", "v1"], schema),
                 crd("other.io", "Widget", ["v1"])]
        reordered = json.loads(json.dumps(items[::-1], sort_keys=True))
        reordered[1]["spec"]["versions"].reverse()
        outputs = []
        for snapshot in (items, reordered):
            with tempfile.TemporaryDirectory() as work:
                tree = refresh.convert({"items": snapshot}, Path(work))
                outputs.append({str(p.relative_to(tree)): p.read_bytes() for p in tree.rglob("*.json")})
        self.assertEqual(outputs[0], outputs[1])
        converted = json.loads(outputs[0]["example.io/widget_v1.json"])
        self.assertEqual(converted["properties"]["modes"]["default"], ["z", "a"])

    def test_exports_hyphenated_kinds_and_versions(self):
        for kind, version, filename in (
            ("Task-Template", "v1", "task-template_v1.json"),
            ("Widget", "v1-preview", "widget_v1-preview.json"),
        ):
            with self.subTest(kind=kind, version=version), tempfile.TemporaryDirectory() as work:
                snapshot = {"items": [crd("example.io", kind, [version])]}
                tree = refresh.convert(snapshot, Path(work))
                schema = json.loads((tree / "example.io" / filename).read_text())
                jsonschema.Draft4Validator.check_schema(schema)

    def test_root_metadata_constraints_allow_standard_fields(self):
        metadata = {"type": "object", "properties": {
            "name": {"type": "string", "pattern": "^sample-"},
        }}
        schema = {"type": "object", "properties": {
            "metadata": metadata,
            "spec": {"type": "object", "properties": {"metadata": metadata}},
        }}
        snapshot = {"items": [crd("example.io", "Widget", ["v1"], schema)]}
        with tempfile.TemporaryDirectory() as work:
            tree = refresh.convert(snapshot, Path(work))
            converted = json.loads((tree / "example.io/widget_v1.json").read_text())
        validator = jsonschema.Draft4Validator(converted)
        fields = {"name": "sample-widget", "namespace": "default", "labels": {"tier": "test"}}
        validator.validate({"metadata": fields})
        self.assertFalse(validator.is_valid({"metadata": {**fields, "name": "other"}}))
        self.assertFalse(validator.is_valid({"spec": {"metadata": fields}}))

    def test_preserves_implicit_fields_of_embedded_resources(self):
        schema = {"type": "object", "properties": {
            "templates": {"type": "array", "items": {
                "type": "object", "x-kubernetes-embedded-resource": True,
                "properties": {"replicas": {"type": "integer"}},
                "required": ["replicas"],
            }},
        }}
        snapshot = {"items": [crd("example.io", "Widget", ["v1"], schema)]}
        with tempfile.TemporaryDirectory() as work:
            tree = refresh.convert(snapshot, Path(work))
            converted = json.loads((tree / "example.io/widget_v1.json").read_text())
        jsonschema.Draft4Validator.check_schema(converted)
        validator = jsonschema.Draft4Validator(converted)
        template = {"apiVersion": "example.io/v1", "kind": "Workload", "replicas": 1}
        validator.validate({"templates": [template]})
        validator.validate({"templates": [{**template, "metadata": {"name": "example"}}]})
        validator.validate({"templates": [{**template, "metadata": None}]})
        for key in template:
            with self.subTest(missing=key):
                instance = {name: value for name, value in template.items() if name != key}
                self.assertFalse(validator.is_valid({"templates": [instance]}))
        for invalid in ({"apiVersion": 1}, {"kind": ""}, {"metadata": []}, {"unexpected": True}):
            with self.subTest(invalid=invalid):
                self.assertFalse(validator.is_valid({"templates": [{**template, **invalid}]}))

    def test_preserves_declared_constraints_on_embedded_resources(self):
        schema = {"type": "object", "properties": {
            "template": {"type": "object", "x-kubernetes-embedded-resource": True,
                         "x-kubernetes-preserve-unknown-fields": True, "properties": {
                             "kind": {"type": "string", "enum": ["Workload"], "default": "Workload"},
                             "metadata": {"type": "object", "properties": {
                                 "labels": {"type": "object", "properties": {"tier": {"type": "string"}}},
                             }},
                         }},
        }}
        snapshot = {"items": [crd("example.io", "Widget", ["v1"], schema)]}
        with tempfile.TemporaryDirectory() as work:
            tree = refresh.convert(snapshot, Path(work))
            converted = json.loads((tree / "example.io/widget_v1.json").read_text())
        jsonschema.Draft4Validator.check_schema(converted)
        validator = jsonschema.Draft4Validator(converted)
        template = {"apiVersion": "example.io/v1", "spec": {"arbitrary": [1, True]},
                    "metadata": {"name": "example", "labels": {"tier": "test", "extra": "ok"}}}
        validator.validate({"template": template})
        self.assertFalse(validator.is_valid({"template": {"kind": "Workload"}}))
        self.assertFalse(validator.is_valid({"template": {**template, "kind": "Other"}}))
        self.assertFalse(validator.is_valid({"template": {
            **template, "metadata": {"labels": {"tier": 1}},
        }}))
        self.assertEqual(converted["properties"]["template"]["properties"]["kind"]["default"], "Workload")

    def test_rejects_duplicate_elements_in_list_sets(self):
        schema = {"type": "object", "properties": {"spec": {
            "type": "object", "properties": {
                "members": {"type": "array", "items": {"type": "string"},
                            "x-kubernetes-list-type": "set"},
                "steps": {"type": "array", "items": {"type": "string"},
                          "x-kubernetes-list-type": "atomic"},
            },
        }}}
        snapshot = {"items": [crd("example.io", "Widget", ["v1"], schema)]}
        with tempfile.TemporaryDirectory() as work:
            tree = refresh.convert(snapshot, Path(work))
            converted = json.loads((tree / "example.io/widget_v1.json").read_text())
        jsonschema.Draft4Validator.check_schema(converted)
        validator = jsonschema.Draft4Validator(converted)
        validator.validate({"spec": {"members": ["api", "web"], "steps": ["run", "run"]}})
        with self.assertRaises(jsonschema.ValidationError):
            validator.validate({"spec": {"members": ["api", "api"]}})

    def test_preserves_exponent_numbers_in_json_snapshot(self):
        schema = {"type": "object", "properties": {
            "threshold": {"type": "number", "maximum": 1e-6, "default": 1e-7},
        }}
        snapshot = {"items": [crd("example.io", "Widget", ["v1"], schema)]}
        with tempfile.TemporaryDirectory() as work:
            tree = refresh.convert(snapshot, Path(work))
            converted = json.loads((tree / "example.io/widget_v1.json").read_text())
        jsonschema.Draft4Validator.check_schema(converted)
        validator = jsonschema.Draft4Validator(converted)
        validator.validate({"threshold": 1e-7})
        self.assertFalse(validator.is_valid({"threshold": 1e-5}))
        self.assertEqual(converted["properties"]["threshold"]["default"], 1e-7)

    def test_combinators_preserve_sibling_fields(self):
        schema = {"type": "object", "properties": {
            "spec": {"type": "object", "properties": {
                "mode": {"type": "string"}, "replicas": {"type": "integer"},
            }},
        }}
        active = {"properties": {"spec": {
            "properties": {"mode": {"enum": ["active"]}}, "required": ["mode"],
        }}, "required": ["spec"]}
        for keyword in ("allOf", "anyOf", "oneOf", "not"):
            with self.subTest(keyword=keyword), tempfile.TemporaryDirectory() as work:
                rule = active if keyword == "not" else [active]
                snapshot = {"items": [crd("example.io", "Widget", ["v1"], {**schema, keyword: rule})]}
                tree = refresh.convert(snapshot, Path(work))
                converted = json.loads((tree / "example.io/widget_v1.json").read_text())
                jsonschema.Draft4Validator.check_schema(converted)
                validator = jsonschema.Draft4Validator(converted)
                valid_mode, invalid_mode = (
                    ("passive", "active") if keyword == "not" else ("active", "passive")
                )
                valid = {"apiVersion": "example.io/v1", "kind": "Widget",
                         "spec": {"mode": valid_mode, "replicas": 1}}
                validator.validate(valid)
                self.assertFalse(validator.is_valid({
                    **valid, "spec": {**valid["spec"], "mode": invalid_mode},
                }))
                with self.assertRaises(jsonschema.ValidationError) as failure:
                    validator.validate({**valid, "spec": {**valid["spec"], "unexpected": True}})
                self.assertEqual(failure.exception.validator, "additionalProperties")

    def test_blocked_publish_preserves_existing_catalog(self):
        for blocker in ("file", "dangling symlink"):
            with self.subTest(blocker=blocker), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                utilities = root / "Utilities"
                utilities.mkdir()
                for script in ("refresh.py", "openapi2jsonschema.py"):
                    shutil.copyfile(ROOT / "Utilities" / script, utilities / script)
                group = root / "current.example"
                group.mkdir()
                old_schema = group / "widget_v1.json"
                original = '{"description": "old schema"}\n'
                old_schema.write_text(original)
                destination = root / "unavailable.example"
                if blocker == "file":
                    destination.write_text("keep me")
                else:
                    destination.symlink_to(root / "missing")
                snapshot = root / "input.json"
                snapshot.write_text(json.dumps({"items": [
                    crd("current.example", "Widget", ["v2"]),
                    crd("unavailable.example", "Widget", ["v1"]),
                ]}))
                result = subprocess.run(
                    [sys.executable, str(utilities / "refresh.py"), "--input", str(snapshot)],
                    cwd=root, capture_output=True, text=True, timeout=30, check=False,
                )
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(list(group.iterdir()), [old_schema], result.stderr)
                self.assertEqual(old_schema.read_text(), original)
                self.assertEqual(result.stderr.strip(),
                                 f"Stopped: Refusing to overwrite schema destination: {destination}")

    def test_staging_failure_preserves_existing_catalog(self):
        self.assert_publish_preserves_existing_catalog("staging")

    def test_switch_failure_restores_existing_catalog(self):
        self.assert_publish_preserves_existing_catalog("switch")

    def test_interrupt_after_rename_restores_existing_catalog(self):
        for move in ("backup", "replacement"):
            with self.subTest(move=move):
                self.assert_publish_preserves_existing_catalog(move)

    def assert_publish_preserves_existing_catalog(self, failure):
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as work:
            root = Path(directory)
            original = {
                "current.example/widget_v1.json": b'{"description": "local edit"}\n',
                "current.example/notes/local.txt": b"keep these notes\n",
                "stale.example/old_v1.json": b'{"description": "old group"}\n',
                "README.md": b"catalog\n",
            }
            for filename, contents in original.items():
                path = root / filename
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(contents)
            tree = refresh.convert({"items": [
                crd("current.example", "Widget", ["v1"]),
                crd("new.example", "Widget", ["v1"]),
            ]}, Path(work))
            copytree, rename = shutil.copytree, Path.rename
            interrupt_at = {
                "backup": root / ".crds-refresh/originals/current.example",
                "replacement": root / "new.example",
            }.get(failure)
            error = (KeyboardInterrupt() if interrupt_at else
                     OSError(errno.ENOSPC, f"injected {failure} failure"))

            def copy_group(source, destination):
                copytree(source, destination)
                if source.name == "new.example":
                    raise error

            def switch_group(source, destination):
                if destination == root / "new.example":
                    self.assertEqual((root / "current.example/widget_v1.json").read_bytes(),
                                     (tree / "current.example/widget_v1.json").read_bytes())
                    with self.assertRaisesRegex(RuntimeError, "Refresh workspace already exists"):
                        refresh.publish(tree, root)
                    if failure == "switch":
                        raise error
                moved = rename(source, destination)
                if destination == interrupt_at:
                    raise error
                return moved

            if failure == "staging":
                inject_failure = patch.object(shutil, "copytree", side_effect=copy_group)
            else:
                inject_failure = patch.object(Path, "rename", autospec=True,
                                              side_effect=switch_group)
            with inject_failure, self.assertRaises(type(error)) as raised:
                refresh.publish(tree, root)
            self.assertIs(raised.exception, error)
            self.assertEqual({str(path.relative_to(root)): path.read_bytes()
                              for path in root.rglob("*") if path.is_file()}, original)
            self.assertEqual({path.name for path in root.iterdir()},
                             {"README.md", "current.example", "stale.example"})

    def test_exports_only_served_versions_with_their_own_schemas(self):
        item = crd("example.io", "Widget", ["v1beta1", "v1", "v2"])
        retired, stable, newer = item["spec"]["versions"]
        retired["served"] = False
        for version, value_type in ((stable, "string"), (newer, "integer")):
            version["served"] = True
            version["schema"]["openAPIV3Schema"] = {
                "type": "object", "properties": {"value": {"type": value_type}},
            }
        with tempfile.TemporaryDirectory() as work:
            group = refresh.convert({"items": [item]}, Path(work)) / "example.io"
            self.assertEqual({path.name for path in group.iterdir()},
                             {"widget_v1.json", "widget_v2.json"})
            for name, valid, invalid in (("v1", "five", 5), ("v2", 5, "five")):
                with self.subTest(version=name):
                    schema = json.loads((group / f"widget_{name}.json").read_text())
                    validator = jsonschema.Draft4Validator(schema)
                    validator.validate({"value": valid})
                    self.assertFalse(validator.is_valid({"value": invalid}))

    def test_rejects_snapshot_with_no_served_versions(self):
        item = crd("example.io", "Widget", ["v1"])
        item["spec"]["versions"][0]["served"] = False
        with self.assertRaisesRegex(RuntimeError, "No served CRD versions"):
            refresh.expected_schemas({"items": [item]})

    def test_rejects_incomplete_crd_lists(self):
        items = [crd("example.io", "Widget", ["v1"])]
        for metadata in ({"continue": "next-page"}, {"remainingItemCount": 1}):
            with self.subTest(metadata=metadata), self.assertRaisesRegex(
                    RuntimeError, "Incomplete CRD list"):
                refresh.expected_schemas({"items": items, "metadata": metadata})
        expected, _ = refresh.expected_schemas({
            "items": items, "metadata": {"continue": "", "remainingItemCount": 0},
        })
        self.assertEqual(expected, {"example.io_widget_v1.json"})

    def test_rejects_invalid_versions_even_with_other_served_crds(self):
        valid = crd("example.io", "Widget", ["v1"])
        missing = crd("example.io", "Tool", [])
        with self.subTest(versions=[]), self.assertRaisesRegex(RuntimeError, "Missing CRD versions"):
            refresh.expected_schemas({"items": [valid, missing]})
        for served in ("false", None):
            invalid = crd("example.io", "Tool", ["v1"])
            invalid["spec"]["versions"][0]["served"] = served
            with self.subTest(served=served), self.assertRaisesRegex(
                    RuntimeError, "Invalid served flag"):
                refresh.expected_schemas({"items": [valid, invalid]})

    def test_rejects_missing_schema_and_duplicate_output_names(self):
        missing = crd("example.io", "Widget", ["v1"])
        del missing["spec"]["versions"][0]["schema"]
        duplicate = crd("example.io", "WIDGET", ["v1"])
        cases = (
            ([missing], "Missing schema: example.io/Widget/v1"),
            ([crd("example.io", "Widget", ["v1"]), duplicate],
             "Duplicate schema: example.io_widget_v1.json"),
        )
        for items, message in cases:
            with self.subTest(message=message), self.assertRaisesRegex(RuntimeError, message):
                refresh.expected_schemas({"items": items})

    def test_rejects_invalid_converted_schema_before_publication(self):
        schema = {"type": "object", "properties": {"count": {"type": "int"}}}
        snapshot = {"items": [crd("example.io", "Widget", ["v1"], schema)]}
        with tempfile.TemporaryDirectory() as work, self.assertRaisesRegex(
                RuntimeError, "Invalid schema: example.io_widget_v1.json"):
            refresh.convert(snapshot, Path(work))

    def test_allows_re2_patterns_in_converted_schemas(self):
        schema = {"type": "object", "properties": {"name": {"type": "string", "pattern": r"\pZ"}}}
        snapshot = {"items": [crd("example.io", "Widget", ["v1"], schema)]}
        with tempfile.TemporaryDirectory() as work:
            tree = refresh.convert(snapshot, Path(work))
            self.assertEqual(json.loads((tree / "example.io/widget_v1.json").read_text()), schema)

    def test_converts_explicitly_nullable_schema_types(self):
        literal = {"type": "string", "nullable": True}
        schema = {"type": "object", "required": ["labels"], "properties": {
            "labels": {"type": "object", "nullable": True,
                       "additionalProperties": {"type": "string"}},
            "ports": {"type": "array", "items": {
                "type": "string", "format": "int-or-string", "nullable": True,
                "enum": [None, 80, "http"],
            }},
            "name": {"type": "string", "nullable": False},
            "payload": {"type": "object", "default": literal},
        }}
        snapshot = {"items": [crd("example.io", "Widget", ["v1"], schema)]}
        with tempfile.TemporaryDirectory() as work:
            tree = refresh.convert(snapshot, Path(work))
            converted = json.loads((tree / "example.io/widget_v1.json").read_text())
        jsonschema.Draft4Validator.check_schema(converted)
        validator = jsonschema.Draft4Validator(converted)
        validator.validate({"labels": None, "ports": [None, 80, "http"]})
        validator.validate({"labels": {"tier": "backup"}, "name": "example"})
        for instance in ({}, {"labels": {"tier": 1}}, {"labels": None, "name": None},
                         {"labels": None, "ports": [81]}):
            with self.subTest(instance=instance):
                self.assertFalse(validator.is_valid(instance))
        self.assertEqual(converted["properties"]["payload"]["default"], literal)

    def test_preserves_unknown_fields_alongside_declared_properties(self):
        schema = {"type": "object", "properties": {
            "config": {"type": "object", "x-kubernetes-preserve-unknown-fields": True,
                       "properties": {
                           "spec": {"type": "object", "properties": {"mode": {"type": "string"}}},
                           "labels": {"type": "object", "additionalProperties": {"type": "string"}},
                       }},
        }}
        snapshot = {"items": [crd("example.io", "Widget", ["v1"], schema)]}
        with tempfile.TemporaryDirectory() as work:
            tree = refresh.convert(snapshot, Path(work))
            converted = json.loads((tree / "example.io/widget_v1.json").read_text())
        jsonschema.Draft4Validator.check_schema(converted)
        validator = jsonschema.Draft4Validator(converted)
        validator.validate({"config": {"spec": {"mode": "active"}, "labels": {"tier": "test"},
                                       "extension": {"arbitrary": [1, True]}}})
        self.assertFalse(validator.is_valid({"config": {"spec": {"unexpected": True}}}))
        self.assertFalse(validator.is_valid({"config": {"labels": {"tier": 1}}}))

    def test_rejects_empty_and_unsafe_input(self):
        with self.assertRaisesRegex(RuntimeError, "no CRDs"):
            refresh.expected_schemas({"items": []})
        with self.assertRaisesRegex(RuntimeError, "Unsafe group"):
            refresh.expected_schemas({"items": [crd("../evil", "Kind", ["v1"])]})
        for group in (".", ".."):
            with self.subTest(group=group), self.assertRaisesRegex(RuntimeError, "Unsafe group"):
                refresh.expected_schemas({"items": [crd(group, "Kind", ["v1"])]})
        with self.assertRaisesRegex(RuntimeError, "Unsafe kind"):
            refresh.expected_schemas({"items": [crd("a.io", "Task/Template", ["v1"])]})
        with self.assertRaisesRegex(RuntimeError, "Unsafe version"):
            refresh.expected_schemas({"items": [crd("a.io", "Kind", ["v1/../x"])]})


if __name__ == "__main__":
    unittest.main()
