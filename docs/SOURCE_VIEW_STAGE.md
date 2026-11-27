# Source view stage

Some upstream trees contain separately licensed optional components alongside
their open-source application. Preserve the exact original snapshot, then use
an explicit source-view recipe for a companion export. This operation neither
patches upstream code nor rebuilds/repackages its binary.

```json
{
  "schema": 1,
  "snapshot_manifest_sha256": "<exact completed snapshot manifest SHA256>",
  "exclude_directories": ["separately_licensed_component"],
  "reason": "Source companion for the selected open-source variant"
}
```

```sh
karyo-builder source-view view.json --snapshot out/snapshot --output out/views
```

The completed source-snapshot manifest and archive hashes must match. Exclusions
name canonical relative directories and match whole path components, without
globs, overlapping prefixes or implicit empty matches. A retained symlink into
an excluded directory stops export instead of silently producing a broken view.
The operation streams a new archive and records retained member hashes/modes,
the original archive/manifest identity, the policy and exporter hash. Retained
source bytes are unchanged, the original snapshot is untouched and no upstream
script is executed. Failure results remain separate from complete outputs.

Selection is supplied by the distribution after reviewing actual upstream
license boundaries. Builder does not infer licenses, decide redistribution
rights, assert compilation readiness or prove reproduction of a binary. The
manifest explicitly records no build execution and no license verdict. Keep
upstream copyright/license files and build instructions with the selected tree.
