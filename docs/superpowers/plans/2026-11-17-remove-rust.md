# Retire the Rust implementation

**Goal:** Keep Ken's Python implementation as the maintained product, as requested by Andrés.

**Architecture:** Remove the separate Cargo workspace and its native backends, migration tooling, differential suites, CI and migration plans. Preserve Python runtime behavior, Rust-language analysis and unrelated local edits. The removed implementation remains available in Git history.

**Tech stack:** Python, pytest, Hatch and existing Python CI.

## Constraints

- No changes to Infinidev or Bruma configuration, installed commands or indexes.
- Preserve the existing three retrieval edits and untracked stale-catalog test byte for byte.
- Keep Rust parser support, language fixtures and Python dependencies such as tree-sitter-rust.
- Remove only tracked migration source; do not delete ignored caches, receipts or other worktrees.
- Leave the change uncommitted for review.

## Tasks

- [x] Inventory migration-only files and retained consumers; save baseline and local hashes outside the repository.
- [x] Remove Cargo workspace, native backends, migration tools/tests, Rust workflows/actions and obsolete migration documentation.
- [x] Remove the migration fixture restore from Python CI; document the Python-only implementation and local validation artifacts.
- [x] Verify retained source has no imports or dependencies on removed paths, collect Python tests, run focused CLI/MCP/parser tests and build the Python package.
- [x] Review the removal manifest and ensure pre-existing local edits remain byte-identical.

## Review focus

Python installation and packaging must remain independent of Cargo. Rust source analysis remains supported. No test may import removed migration tooling. CI must retain Python tests, typing and wheel smoke checks. No local retrieval edits or external installations may be overwritten.

## Verification results

- Removed 2,207 tracked migration-only files; deletion set exactly matches the saved manifest.
- Python package built offline (sdist and wheel); isolated wheel installation, structural catalogue and regex/IR smoke passed.
- Isolated installed-package environment collected 15,401 tests without collection errors.
- Focused suite: 104 passed (Python/Rust parsers, MCP startup/schema, compact output, filtering, Codex/skills installation and status).
- Original local retrieval edits and stale-catalog test retain their saved SHA-256 hashes.
- No remaining tracked Cargo manifests, Rust implementation source or references to removed migration paths.
- `git diff --check` passed. No complete test-suite or mypy pass is claimed.
- The initial development environment lacked the installed package/MCP dependencies; validation used a separate offline-created environment without changing the active installation.

Evidence and removal manifest: `/home/andres/.cache/ken-validation/remove-rust-2026-11-17/`.
