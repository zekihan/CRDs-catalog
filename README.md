# CRDs-catalog

JSON schemas for the CustomResourceDefinitions installed in the
[homelab](https://github.com/zekihan/homelab) cluster, laid out for
[kubeconform](https://github.com/yannh/kubeconform):

```
<group>/<lowercase-kind>_<lowercase-version>.json
```

Only CRDs that run in the cluster live here. Homelab CI lists this catalog
before [datreeio/CRDs-catalog](https://github.com/datreeio/CRDs-catalog), so a
schema missing here falls back to upstream:

```sh
kubeconform \
  -schema-location default \
  -schema-location 'https://raw.githubusercontent.com/zekihan/CRDs-catalog/main/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json' \
  -schema-location 'https://raw.githubusercontent.com/datreeio/CRDs-catalog/main/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json' \
  manifests.yaml
```

Kubeconform checks manifests against JSON Schema constraints. The Kubernetes API
server separately evaluates [CEL validation rules][cel] in
`x-kubernetes-validations`. For example, strict kubeconform validation can pass a
`VolumeSnapshot` with both `spec.source.persistentVolumeClaimName` and
`spec.source.volumeSnapshotContentName` set, even though the
[exported CEL rule](snapshot.storage.k8s.io/volumesnapshot_v1.json#L43) requires
exactly one of those fields.

To exercise CEL rules through admission validation, run
`kubectl apply --dry-run=server -f manifests.yaml` against a cluster with the
corresponding CRDs installed.

[cel]: https://kubernetes.io/docs/tasks/extend-kubernetes/custom-resources/custom-resource-definitions/#validation-rules

## Refresh

```sh
python3 -m venv .venv
.venv/bin/pip install --require-hashes --only-binary=:all: -r requirements.txt
.venv/bin/python Utilities/refresh.py --context cluster-1
git diff --stat
.venv/bin/python -m unittest discover -s Utilities/tests
```

`refresh.py` exports served CRD versions and replaces every non-hidden top-level
directory whose name contains a dot, so removed CRDs disappear too. Do not keep
unrelated files in those directories. `--input crds.json` reads a saved
`kubectl get crds -o json` instead of contacting the cluster; it still replaces
the catalog directories. Use a complete snapshot. The export stops before
publication if the list is empty or indicates more pages, a CRD lacks versions,
a served flag is not a boolean, a schema is missing or fails Draft 4 validation,
or output names collide.
Publication stages replacements on the catalog filesystem and keeps the old
directories until the switch succeeds.
If a switch fails, it restores the old directories. If restoration is incomplete,
the error gives the path to the retained workspace for recovery.

`Utilities/openapi2jsonschema.py` comes from kubeconform through
datreeio/CRDs-catalog, with a fix that only descends into subschemas, so
defaults, enums and properties named `properties` convert correctly.
