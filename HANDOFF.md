# os-download Handoff

## Current State

- Package version: `0.1.5` (release candidate; not tagged or published).
- CI tests Python 3.10 and 3.13, lints, builds the package, checks source-distribution boundaries, and smoke-tests both CLIs on Linux, macOS, and Windows.
- Release builds repeat locked lint/tests and smoke-test the built wheel before OIDC publication.
- The mirror canary retries transient failures, preserves diagnostics, and closes stale alerts after recovery.
- Dependabot checks Python, npm, and GitHub Actions dependencies weekly.
- External GitHub Actions are pinned to full commit SHAs; default workflow permissions are read-only, with issue and OIDC writes scoped to the jobs that need them.
- Contributor and security-reporting guidance lives in `CONTRIBUTING.md` and `SECURITY.md`; GitHub private vulnerability reporting is enabled.

## Verification Baseline

```bash
UV_CACHE_DIR=/tmp/uv-cache uv sync --locked
UV_CACHE_DIR=/tmp/uv-cache uv run ruff check
UV_CACHE_DIR=/tmp/uv-cache uv run pytest -q
UV_CACHE_DIR=/tmp/uv-cache uv build
pnpm audit --audit-level high
```

## Current Maintenance

The `fix/v0.1.5-hardening` branch binds verification markers to the stable requested source URL, resolves checksums against the effective mirror and published filename when `--output` renames a file, terminates curl/aria2 options before URLs, makes file logging non-fatal, isolates rotating Fedora keys, closes streaming responses on every path, and corrects curl identity and resume totals.

The follow-up hardening branch makes `--no-resume` clear aria2 partial state, restores cached Mido scripts from the pinned commit before execution, removes the competing per-file stdin prompt, and recognizes signed or tokenized ISO URLs by their parsed path.

Repository maintenance removes generated finder output from Git, pins workflow actions and permissions, narrows source-distribution contents, adds npm Dependabot coverage, moves package metadata to one version source, updates Ruff to 0.16.7, and uses installed command names in user-facing hints.

Verified locally on Python 3.10 and 3.13: Ruff passed; each interpreter passed 106 tests with 2 optional-backend skips; wheel and source archives built; an unrelated untracked file was excluded from the sdist; both archives installed into clean environments and both CLIs reported 0.1.5; all workflow YAML parsed; all 15 live finders resolved; and Python plus pnpm audits reported no known dependency vulnerabilities.

Follow-up verification: Python 3.10 and 3.13 each passed 111 tests with 2 optional-backend skips; Ruff, package builds, and the pnpm audit passed.

The download integrity fixes redact URL credentials, query strings, and fragments in finder
and downloader logs. A partial download can only resume with saved metadata for the same
source, mirror, and strong ETag. Curl restarts from byte zero. Malformed verification
markers are treated as cache misses.

Regression tests were written and run before the fixes. The final suite passed 127 tests
on Python 3.10, 3.11, and 3.13 using locally available dependencies. Each run skipped two
integration tests because aria2c was unavailable. Ruff, both CLI smoke checks, the lockfile
check, the dependency compatibility check, and the source and wheel builds passed. The
project does not configure a type checker. The Python dependency audit reported four
existing advisories in the unchanged lockfile: PYSEC-2026-4320 for certifi and
PYSEC-2026-4175, PYSEC-2026-4176, and PYSEC-2026-4177 for urllib3.

The lockfile updates certifi to `2026.11.20` and urllib3 to `2.8.1`. The four advisories
above are resolved, and `uv audit --locked` reported no known vulnerabilities or adverse
project statuses across 18 packages. Fresh locked environments on Python 3.10, 3.11, and
3.13 each passed 127 tests, Ruff, and both CLI smoke checks, with two tests skipped per
interpreter because aria2c was unavailable. The wheel and source distribution built.

## Durable Notes

- Follow `AGENTS.md`; keep user-facing setup and release instructions in `README.md`.
- Keep README screenshots aligned with CLI help and dashboard behavior before release tags.
- Recheck finder modules when upstream distribution pages change.
- README image rendering uses the locked Playwright development dependency. Run `pnpm install --frozen-lockfile`, `pnpm exec playwright install chromium`, then `pnpm render-images`.
