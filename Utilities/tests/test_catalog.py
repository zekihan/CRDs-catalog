import importlib.util
import json
import unittest
from pathlib import Path

import jsonschema

ROOT = Path(__file__).parents[2]
META = jsonschema.Draft4Validator(jsonschema.Draft4Validator.META_SCHEMA)
spec = importlib.util.spec_from_file_location(
    "openapi2jsonschema", ROOT / "Utilities/openapi2jsonschema.py"
)
converter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(converter)


def catalog_files():
    return sorted(ROOT.glob("[!.]*.*/*.json"))


class CatalogTests(unittest.TestCase):
    def test_expected_cluster_groups_are_present(self):
        # Served CRD groups observed in cluster-1 on 2026-11-25.
        expected = {
            "acme.cert-manager.io", "argoproj.io", "cert-manager.io",
            "external-secrets.io", "externaldns.k8s.io", "gateway.networking.k8s.io",
            "generators.external-secrets.io", "helm.cattle.io", "hub.traefik.io",
            "k3s.cattle.io", "longhorn.io", "nfd.k8s-sigs.io", "policy.cert-manager.io",
            "postgres-operator.crunchydata.com", "snapshot.storage.k8s.io", "traefik.io",
            "trust.cert-manager.io", "upgrade.cattle.io",
        }
        actual = {path.parent.name for path in catalog_files()}
        self.assertFalse(expected - actual, f"Missing catalog groups: {sorted(expected - actual)}")

    def test_every_schema_is_valid_and_named_for_kubeconform(self):
        files = catalog_files()
        self.assertTrue(files, "catalog has no schemas")
        for path in files:
            with self.subTest(path=str(path.relative_to(ROOT))):
                self.assertRegex(path.parent.name, r"^[a-z0-9.-]+$")
                self.assertRegex(path.name, r"^[a-z][a-z0-9-]*_[a-z][a-z0-9-]*\.json$")
                # Patterns use RE2 syntax such as \\pZ, which Python's format checker rejects.
                META.validate(json.loads(path.read_text()))

    def test_gateway_named_addresses(self):
        address = {"type": "NamedAddress", "value": "shared-gateway"}
        for version in ("v1", "v1beta1"):
            path = ROOT / "gateway.networking.k8s.io" / f"gateway_{version}.json"
            schema = json.loads(path.read_text())
            for section in ("spec", "status"):
                with self.subTest(version=version, section=section):
                    addresses = schema["properties"][section]["properties"]["addresses"]
                    validator = jsonschema.Draft4Validator(addresses)
                    validator.validate([address])
                    self.assertFalse(validator.is_valid([{**address, "unknown": True}]))
                    self.assertFalse(validator.is_valid([{**address, "value": 42}]))
                    self.assertEqual(validator.is_valid([{"type": "NamedAddress"}]), section == "spec")

    def test_published_schemas_enforce_kubernetes_extensions(self):
        def check(schema):
            if schema.get("nullable") is True and "type" in schema:
                self.assertIn("null", schema["type"])
            if schema.get("x-kubernetes-list-type") == "set":
                self.assertIs(schema.get("uniqueItems"), True)
            if schema.get("x-kubernetes-int-or-string") is True:
                types = schema.get("type") or [
                    option.get("type") for option in schema.get("anyOf", [])
                ]
                self.assertIn("integer", types)
                self.assertIn("string", types)
            for child in converter.schema_children(schema):
                check(child)

        for path in catalog_files():
            with self.subTest(path=str(path.relative_to(ROOT))):
                check(json.loads(path.read_text()))


if __name__ == "__main__":
    unittest.main()
