---
name: writing-tests
description: Choose meaningful test boundaries for Pyracast tenant operations, durable collection jobs, provider adapters and irradiance calculations.
---

## Test helpers

- `tests/support/job_states.py` (`seed_completed_meter_history` and transition builders)
- `tests/support/prepared_rows.py` (`prepared`), `tests/support/lock_order.py`, `tests/support/domain.py`, `tests/support/excel_standard.py`
- `tests/conftest.py` (`migration`, `browser`, `live` markers), `tests/settings.py`, `pyproject.toml` (strict mypy covers tests)

## Boundaries and isolation

- Test observable behavior at the narrowest proving boundary. Keep fixtures local unless shared in `tests/support/`; never import one test module from another.
- Keep numerical tests independent of Django, HTTP and queues. Check invariants from `docs/IRRADIANCE.md` and `docs/FORECAST_METHOD.md` (incomplete days, interval energy conservation, DST transitions) against independent references — never compute expected values with the implementation under test.
- Use real PostgreSQL for transactions, uniqueness, quotas and concurrency. Exercise every writer (API, admin, workers). Prove tenant isolation with distinct authenticated identities across list, detail, mutation and worker paths.
- Fake external I/O only at the adapter boundary while exercising production writers, locks, parsers and validation. Preserve units, missingness, timestamps and provenance; helpers never swallow errors, and fakes emit only reachable states. Fixtures do not prove live-provider accuracy.

## State setup and performance

- Reach lifecycle states through production transitions, never raw status writes (`.update(status=...)`, `objects.create(..., status=...)`, `save(update_fields=...)`, `setattr`, dict unpacking). Use `tests/support/job_states.py` builders when present (`tests/test_suite_conventions.py` blocks new raw writes on guarded states); use `seed_completed_meter_history` for bulk completed-history backdrops. If no production transition can reach a needed state, stop and report it as a finding.
- Reuse expensive multi-second states per worker with `prepared` (`tests/support/prepared_rows.py`). Keep histories, horizons and clocks minimal. Bound query counts on recurring/page/locked queries at ~10× current row volume.
- Durable jobs: cover duplicate delivery, interrupted leases, stale revisions, retry budget consumption and publication after approval changes. Synchronize concurrent tests with events and bounded timeouts, not sleeps.

## Assertions, browser and migrations

- Prove every regression test fails before the fix. Give each compared side distinct values, assert state changed by the action, and check public outcomes rather than private call counts. Skips must name the missing resource; configured unreachable dependencies must fail.
- Browser specs assert on named single elements (no bare `alert`/`status` role or page-wide counts), and navigation helpers wait until the target view is visible. Every new or changed browser spec must pass five times in a row without retries (`--repeat-each 5 --retries 0`) before pushing.
- Write migration tests only for a leaf migration that transforms, refuses or locks existing rows, forward-only (empty -> predecessor -> leaf on disposable PostgreSQL; no reversal tests), and delete them once production has applied the migration.
