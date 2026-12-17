# Explicit package build targets

The optional `build.targets` list selects literal CMake build targets for a
package whose install component occupies only part of a larger project:

```json
"build": {
  "directory": ".",
  "component": "darling-picker-runtime",
  "targets": ["karyo-darling-picker", "karyo-darling-picker-test"]
}
```

For the matching CLI component, select `karyo-darling-core` as its sole target.
The stock recipes omit both lists to stay compatible with a full package set.
Use the picker example above only in a test-enabled build. For a build without
tests, omit the test executable.

Invoke that picker recipe with `--test-regex '^darling-picker-lifecycle$'` so the requested
test executables belong to the selected graph. CMake builds all transitive
dependencies and generated translations normally. Install-component selection,
native ELF/dependency inspection and DEB validation are unchanged. A target does
not authorize a skipped test to be reported as passed. `--build-only` retains
its existing explicit not-run record.

Absent targets preserve the existing complete-project build. A package set must
either declare targets for every member or for none; explicit lists are combined
in first-seen order. Recipe hashes and the native command log retain the selected
targets. This reduces unrelated compilation, not the requested application or
its validation scope. Interrupted older jobs remain unaccepted; they are not
silently reused as a successful target build.


[Native observations](VALIDATION_PACKAGE_TARGETS.json) record the real picker
and lifecycle graph: 46 build steps instead of the earlier 766-step whole-project
build, passing selected CTest and a byte-identical 126960-byte DEB. The earlier
host controller timeout remains a separate failure. All 96 existing Builder
unit cases pass. No engine runtime or whole-image acceptance is inferred.
