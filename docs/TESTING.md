# Testing strategy

`scholar-fetch` uses a fast offline suite for deterministic behavior and a
separate real-sandbox workflow for network integration. Tests must never use
campus credentials, tokens, signed URLs, or live proxy configuration.

## Offline suite

```bash
python -m pytest
python -m ruff check src tests scripts
python -m ruff format --check src tests scripts
python -m mypy --no-incremental src/scholar_fetch
python -m mypy --no-incremental scripts/verify_release.py

# Optional local coverage report; subprocess-only sandbox code is not measured.
python -m coverage run --branch -m pytest
python -m coverage report
```

CI runs the suite on Python 3.10–3.12 across Ubuntu 22.04/24.04 and adds a
focused arm64 job. An autouse pytest guard blocks DNS and IPv4/IPv6 connections
in the test process, so accidental online tests fail immediately. Subprocesses
are not covered by the guard and must remain explicitly mocked. Keep the default
suite network-free and reasonably fast; prefer behavior-focused tests over
implementation-detail duplication.

## High-value fault injection

### HF Git/LFS transfers

- partial Range `206` response and exact `Content-Range` validation;
- server ignoring Range and restarting from byte zero;
- truncated, oversized, and checksum-invalid partial files;
- complete partial reuse without a network request;
- concurrent files sharing one progress total;
- reused files not counted as newly downloaded bytes;
- progress throttling with a guaranteed final event.

### GCS and plans

- generation-pinned single objects and recursive prefixes;
- changed, missing, extra, or reordered objects in an approved recursive plan;
- CRC32C and generation mismatch before publication;
- Range resume and ignored Range behavior;
- plan destination symlink rejection without resolving the link away.

### Multi-connection Range downloads

- auto and explicit connection planning around the minimum split size;
- 1 MiB-aligned ranges and exact final-range sizing;
- partial-range resume from persisted control files;
- per-range retry with partial data preserved;
- non-206 responses falling back to single-stream downloads;
- corrupt or oversized parts being discarded safely;
- atomic assembly, final digest verification, and control-file cleanup;
- progress accounting for resumed versus newly downloaded bytes;
- dry-run range plans without writing control files.

### Publication and recovery

Simulate failures at each journal state and verify:

- staged files are not published before verification;
- atomic rollback removes only files created by the current job;
- unrelated destination files remain untouched;
- a complete manifest can be verified and reused offline;
- interrupted publication can be recovered without deleting the journal.

### Offline batch validation

`batch --validate` must prove that it does not:

- construct a `Channel`;
- activate ScholarTool;
- read credentials or invoke a provider;
- access the network;
- create destination or metadata directories.

Cover invalid argument names, scalar/list/boolean types, choices, required
positionals, dependency cycles, stable topological order, symlink destinations,
and non-writable parents.

### Sandbox and plugins

- package runtime modules can use relative imports;
- Python-runtime adapters receive the combined CA environment;
- invalid or reserved adapter names fail during discovery;
- portal probes reject signed query strings and userinfo;
- same-host redirects stop at the configured limit;
- cross-host redirect targets are returned without being requested;
- TLS verification failures become actionable `auth_required` results.

### Cleanup and release artifacts

- symlink and special-file rejection in every deletion path;
- manifests, active journals, and published files are never pruning candidates;
- dry-run performs safety checks without writes;
- release verification rejects unsafe paths, duplicate checksum entries,
  unreadable archives, and uncovered distributions.

## Real-sandbox integration

The self-hosted workflow and manual transfer checklist are documented in
[SANDBOX_CI.md](SANDBOX_CI.md). Real tests run only on a trusted, dedicated
runner or workstation and never embed credentials in CI.

## Performance checks

When changing transfer code, also verify:

- progress events remain bounded on high-throughput links;
- LFS and GCS use bounded streaming buffers;
- large repository metadata does not grow without limit;
- retry paths do not re-download verified bytes;
- wheel/sdist builds contain all required profiles, locks, and documentation.
