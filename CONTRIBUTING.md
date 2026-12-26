# Contributing to cdx

## Getting Started

```bash
git clone <repo>
cd cdx-manager
make install
python3 -m pip install -e ".[dev]"
```

Run the test suite before making any changes to establish a clean baseline:

```bash
npm test
npm run lint
```

## README and documentation

The README keeps one short shape, shared with logics-manager: title and badges, the one-line
promise, "Get started in a minute", "What you can do" (a table), and "Documentation" (the docs
index and the closing licence line). A new feature adds at most one row to the "What you can do"
table, linking to its section in `docs/`; its detail goes in the matching page of `docs/`, never in
the README. `test/test_readme_structure_py.py` enforces the shape.

The terminal images in `docs/assets` show invented accounts and real cdx output. After a change to a
table they show, run `python3 scripts/seed_demo_home.py /tmp/cdx-demo --html shots.html` and capture
each `<pre>` again at 2x.

## Workflow

1. Create a branch from `main`.
2. Make your changes.
3. Run the full local validation pipeline (see below).
4. Open a pull request against `main`.

Releases: the GitHub release title is exactly its tag, `vX.Y.Z`, nothing else. The `Upload release checksums` workflow resets it on publish. See [docs/operations.md](docs/operations.md).

## Local Validation

Run before every commit:

```bash
npm run lint
npm test
```

Both commands must pass with no errors before opening a pull request.

## Code Style

- Do not add runtime dependencies unless the feature needs them. Put development-only tools in the `dev` extra.
- `ruff` is the project linter. Keep new files import-clean and free of Pyflakes errors.
- All I/O goes through `stdout`/`stderr` options passed into `main()`, never directly to `sys.stdout`. This keeps every command unit-testable without spawning a subprocess.
- Errors use `CdxError` from `src/errors.py`. Set `exit_code` when a specific exit code matters.
- Do not add comments for self-evident code. Add a comment only when the logic is non-obvious.

## Tests

Tests run through `pytest`. CI also runs `pytest` with coverage reporting for `src/`.

Test files live under `test/` and follow the `test_*_py.py` naming convention.

When adding or changing a command, update the matching `test/test_commands_*_py.py` module. Update `test/test_session_service_py.py` for service-level behaviour and the Rust tray tests for companion changes.

## Adding a Provider

Providers are declared in `src/session_service.py` (`ALLOWED_PROVIDERS`). Adding a new provider requires:

1. Adding the provider name to `ALLOWED_PROVIDERS`.
2. Handling the new provider in `_build_launch_spec`, `_build_login_status_spec`, and `_build_auth_action_spec` in `src/cli.py`.
3. Adding test coverage for the new launch and auth paths.

## Reporting Issues

Open an issue with:

- the command you ran
- the full error output
- the version (`cdx --version`)
- the provider and OS
