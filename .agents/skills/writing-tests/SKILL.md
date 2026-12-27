---
name: writing-tests
description: Choose meaningful test boundaries for Pyracast tenant operations, durable collection jobs, provider adapters and irradiance calculations.
---

Test observable behavior at the narrowest boundary that proves it. Keep fixtures
local unless shared and build test subjects inside tests or fixtures. Shared builders,
fakes and query budgets live in `tests/support/`; a test module never imports another.
`tests/conftest.py` marks modules `migration`, `browser` or `live`. Tests are included in
strict mypy. Shared pytest and coverage settings live in `pyproject.toml`.

Keep numerical tests independent of Django, HTTP and queues. Use independently
computed references and invariants from `docs/IRRADIANCE.md` and
`docs/FORECAST_METHOD.md`, including incomplete
days, interval energy conservation and daylight-saving transitions. Never derive
expected values by calling the implementation under test.

Use real PostgreSQL for transactional, uniqueness, quota and concurrency claims.
Exercise all writers of an invariant, including admin actions and workers. Cover
tenant isolation with separate authenticated identities; checking only list
filters does not prove detail, mutation or worker isolation.

Provider fixtures preserve units, missingness, timestamps and provenance. Fake
external I/O at the adapter boundary rather than mocking every internal operation:
drive the test through the production entry point with its real writer, lock, parser
and validation. A helper never swallows an error, and a fake or fixture produces only
answers and states the real system can reach. Fixtures do not establish live-provider
accuracy.

Reach lifecycle states through the product's own transitions rather than raw
status writes (`.update(status=...)`, `objects.create(..., status=...)`,
`save(update_fields=...)`, `setattr`, or dict unpacking). When a state has a
builder in `tests/support/job_states.py`, use it: it drives the production
transitions with an explicit clock and proves the resulting state, competing
work and next dispatch before returning, and `tests/test_suite_conventions.py`
refuses new raw writes for guarded states. For bulk completed-history backdrops
whose subject is not the transition itself, use `seed_completed_meter_history`
in `tests/support/job_states.py`, which writes the audited completion footprint
set-based and is pinned equivalent to real completion. If a test needs a state no
production transition can reach, stop and record it as a finding rather than
faking the row or inventing a transition.

When many tests start from one state that takes seconds to reach, build it through those
transitions once in each worker with `prepared` in `tests/support/prepared_rows.py`.
Let a history, a horizon or a clock run only as long as the claim needs.
A statement that runs in every cycle, on every page or under a lock is tested with about
ten times today's rows and a bound on its number of queries.

For durable jobs, cover duplicate delivery, interrupted leases, stale revisions,
retry budget consumption and publication after approval changes. Synchronize
concurrent tests with events and use bounded timeouts rather than arbitrary sleeps.

Prove each regression test: break the code the way the bug would and see the test
fail. Give each side of a comparison its own value, and assert the state the action
changed, not one that already held. Assert exact public outcomes, not private call
counts. Environment skips name the required resource; configured but
unreachable dependencies should fail rather than silently skip.

Browser tests name the single element they assert on (never a bare `alert` or
`status` role, and no page-wide count), and helpers that open a view wait until
that view is on screen before returning. Every new or changed browser test passes
five times in a row without retries (`--repeat-each 5 --retries 0`) before it is
pushed.

Write migration tests only for a migration that transforms, refuses or locks existing
rows, only while it is the leaf, forward-only (empty to predecessor to leaf on
disposable PostgreSQL, no reversal tests). Once production has applied it, delete them.
