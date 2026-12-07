# Keep linked user tools available in isolated workspaces

The local launcher and the shipped SSH worker both use the same sandbox
builder. It follows links from the operator's `~/.local/bin` and exposes
selected installations at their original paths with read-only mounts. A
versioned cdx release needs its sibling source files, and a pipx or uv
entry point needs its environment and interpreter. The sandbox retains uv's
managed Python runtimes and mounts individual linked tool environments.

The mount policy assumes an operator-owned, canonical `~/.local/bin` and
selects installation roots using the package layout. It skips unresolved or
foreign-owned links, targets outside the home, unknown hidden home trees,
known credential and state paths, and packages containing recognized
credential filenames. Configured private paths and canonical destinations of
private directory symlinks are also excluded. The tests use synthetic
directories and a disposable Python environment.

The targeted sandbox and worker suite passed 55 cases. Six bubblewrap cases,
including the two new execution tests, skipped because the mission container
cannot set up a nested UID map. Lint passed with the project virtualenv on
PATH after the initial system Python invocation could not find ruff. The wheel
build and npm package dry run passed.

On a Linux host with bubblewrap namespace permissions, require the two
execution tests to run for both local and shipped-worker code:

```bash
CDX_REQUIRE_SANDBOX_TESTS=1 python3 -m pytest -q test/test_workspace_sandbox_tools_py.py -k linked_tools_run_inside_sandbox
```
