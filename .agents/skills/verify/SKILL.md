---
name: verify
description: Verify Pyracast code or tooling changes and distinguish local checks from unverified provider and platform behavior.
---

Run `scripts/check.py` as `AGENTS.md` directs (`SKIPPED web` appears without `web/node_modules`). `PYTEST_XDIST_AUTO_NUM_WORKERS` overrides the worker cap; per-test timeouts live in `docs/flows/developer-quality-gate.md` (`-o timeout=0` after `--` lifts the limit when debugging). `tests/settings.py` pins settings-derived `PYRACAST_*` values; local `.env` still supplies `PG*`, `PYRACAST_RABBITMQ_URL` and live-test gates. Test packaging changes with `uv build --no-sources` (CI imports the wheel outside the checkout). Keep shared tool settings in `pyproject.toml`. Inspect `pytest -ra` skips and report unrun checks accurately.

## Evidence by boundary

- **Tenant access & approval**: authenticated calls as two tenants and an admin.
- **Transactions, leases, quotas & idempotency**: real PostgreSQL with concurrent writers and restart/redelivery cases (mocks cannot prove DB guarantees).
- **Database changes**: follow `docs/DATABASE.md` (migration class, plan evidence, locks, retention entry and independent review from another model family).
- **Provider adapters**: captured/documented fixtures, timeouts and quota accounting; state separately whether authorized live requests ran.
- **Customer responses**: `tests/test_customer_confidentiality.py`.
- **Calculations**: check `docs/IRRADIANCE.md` and `docs/FORECAST_METHOD.md`; verify units, missingness, timezones and numerical invariants against independent references.
- **CI & config**: validate syntax, run local equivalents and inspect a workflow run when available.

## Contract tests before pushing

Search code, tests, docs, help text and templates for every touched name, and run matching contract tests:

| Changed area | Contract test(s) |
| --- | --- |
| Migration / schema / DB rules (`docs/DATABASE.md`) | `tests/test_migration_command.py`, `tests/test_ledgered_migrations.py`, `tests/test_schema_catalog.py`, `tests/test_schema_snapshot.py` |
| New module / test file | `tests/test_import_contract.py`, `tests/test_suite_conventions.py` |
| Account relation / text column | `tests/test_account_erasure.py`, `tests/test_vocabularies.py` |
| Route / request field / API error | `tests/test_route_policy.py`, `tests/test_workspace_isolation.py`, `tests/test_error_raise_sites.py` |
| DB lock order / Excel exports | `tests/test_lock_order.py`, `tests/test_excel_standard.py` |
| Docs / version pins | `tests/test_documentation.py`, `tests/test_version_pins.py` |
| Host alerts / installer / CI | `tests/test_operations_events.py`, `tests/test_operations_contracts.py`, `tests/test_release_workflow.py` |

## Documentation

- Search the guides for changed paths, names, commands and behavior.
- Read affected sections against the implementation and its tests.
- Update or remove invalidated claims and preserve safety conditions.
- Check links, entry points, word ceilings and relevant operational or version contracts.
- Skip doc edits when documented behavior still holds.

Review the diff and callers; report concrete defects and unverified gaps concisely.
