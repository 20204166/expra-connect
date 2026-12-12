# Repository Guide

## Python engineering baseline

Before creating, editing, refactoring, optimizing, or generating Python code—including tests, scripts, tools, migrations, and scaffolding—load the global `senior-python-engineering` skill with the OpenCode `skill` tool (`id: senior-python-engineering`). Apply its general rules and only the task-relevant scopes (for example security, persistence, concurrency, performance, runtime, refactoring, API, and testing). Keep it active through verification.

The active specialized skill retains its workflow and may add stricter domain rules. Explicit task requirements and current repository contracts take precedence; identify and resolve real conflicts rather than silently dropping either constraint. Read-only skills remain read-only; a later separately authorized implementation must load the baseline before Python edits.

This is prompt-level enforcement: OpenCode V2 has no declarative skill-dependency or guaranteed auto-load mechanism. Do not claim that loading is technically enforced by configuration.

Expra Connect is an independent, application-agnostic headless connection
library. Do not add Tk, scanner, hardware, game-engine, or streaming dependencies.
Keep discovery, pairing, authentication, authorization, connection, sharing,
and cluster membership as separate axes.

Use the current checkout, its regression tests, and documented contracts as the
compatibility baseline. External repositories may be consulted as optional
references, but their availability or differences must never block development
or override current local evidence. For runtime, discovery, or pairing changes,
trace local owners, callers, and security boundaries, then add regression tests
for the behavior being preserved.

Never log private keys, HMAC secrets, invitation material, or fencing-token
values. A token's presence may be recorded, never its value. Do not weaken
firewalls or automatically delete persisted state.

## Canonical Boundaries

Keep discovery, pairing/trust, authentication, authorization, connection,
logical sessions, capability sharing, and cluster membership as separate axes.
Never let one substitute for another.

- `session.py` is the canonical owner of logical-session lifetime and
  connection-generation fencing. Logical sessions are process-local and
  ephemeral: never persist or restore them. A replacement socket resumes the
  same logical session; retired generations stay retired permanently (no ABA).
  `assert_current` must always check existence and expiry, including
  `generation=None`. Sessions never create trust, permissions, or authorization.
- `pairing.py` owns directional `TrustedPeer` (outbound) and `PeerGrant`
  (inbound). An inbound grant never implies outbound trust. Pairing never creates
  connection or cluster membership.
- `runtime/trust_transitions.py` coordinates mutation ordering and stale-work
  fencing only; `PairingManager` remains the trust authority. Never hold its
  commit lock over network I/O or approval callbacks. Trust-file commits are
  independent of cluster persistence; failed revoke restores pairing state but
  leaves ephemeral sharing grants cleared.
- Authorization is checked before session use and re-checked after a handler
  runs; a stale session or changed grant must not publish a result.

## Release And Packaging

- Build releases only through `scripts/build_release.sh`. It auto-selects a
  patch/feature/minor four-segment bump via `scripts/release.py prepare-build`,
  builds and verifies native Cython wheels only, then adds their checksums
  without dropping prior manifest rows. Explicit helper bump choices may be
  passed through the wrapper; do not hand-edit `_version.py` (`--bump none` for
  a baseline build).
- Every published release commits all wheels for that version and their entries
  in `dist/SHA256SUMS`; installers must select a compatible exact filename and
  verify its matching checksum. Never replace historical release artifacts.
- Native Cython wheels compile only the explicitly selected modules and keep
  their Python source files. Cython annotation typing remains enabled. Native
  artifacts are platform- and CPython-version-specific. The default release
  build remains native-only; `scripts/build_release.sh --universal` explicitly
  adds a pure-Python `py3-none-any` wheel alongside the native wheel(s).
- `scripts/build_release.sh --universal --pypy-python PATH` optionally benchmarks
  selected connect cases under PyPy using the universal wheel. PyPy results live
  separately under `docs/pypy-performance-results/` and are excluded from
  CPython charts and aggregate scores.
- The wheel must contain only `expra_connect/` and its dist-info. The MCP server
  under `tools/expra_connect_mcp/` is a development-only diagnostic surface and
  must never enter the wheel. `scripts/verify_wheel.py` enforces the headless
  surface.

## Module Size Budget

`tests/test_code_size.py` fails any `src/expra_connect/*.py` over 1000 lines.
`wire_protocol.py` and `runtime.py` sit at that limit: consolidate in place
before adding lines.

## Validation

Run the unittest suite, Ruff, Pyright, and Mypy before claiming completion.
After an editable install (`.venv/bin/pip install -e . --no-build-isolation`)
run without `PYTHONPATH`:

```sh
.venv/bin/python -m unittest discover -s tests -t .
ruff check .
ruff format --check .
pyright
.venv/bin/mypy --ignore-missing-imports src tests
```

The MCP server exposes read-only diagnostics only (`run_checks` profiles
`focused`, `full`, `lint`, `types`). Treat it as an evidence surface, never the
source of truth, and never modify `tools/` to change library behaviour.
`workspace_doctor` reports `READY_WITH_LIMITATIONS` when the configured venv
lacks optional tools (`pytest`, `ruff`, `pyright`), and the `focused` profile can
exceed the MCP request timeout on the full suite.
