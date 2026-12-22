---
name: verify
description: Verify Pyracast code or tooling changes and distinguish local checks from unverified provider and platform behavior.
---

Use `uv run --locked python scripts/check.py` for the shared formatting, lint, type,
Django and test checks; after `npm ci` in `web/` it also checks the API schema, the
generated types and the web static checks, and without `web/node_modules` it says
`SKIPPED web`. `--static-only` skips pytest, `--tests-only` compiles the gettext catalogs and runs pytest, and
arguments after `--` go to pytest unchanged; pass `--no-cov` with a narrowed run, because the
coverage floor applies to the whole suite (`check.py --tests-only -- --no-cov tests/test_api.py`).
`PYTEST_XDIST_AUTO_NUM_WORKERS` overrides the worker cap of six. Every stage prints
its duration. Each test is bound to 360 s (`timeout` in `pyproject.toml`): the worker ends and
the test is reported as `[worker ended]`; pass `-o timeout=0` after `--` to lift the bound while
debugging. `tests/settings.py` fixes every settings-derived `PYRACAST_*` value; a local
`.env` still supplies `PG*`,
`PYRACAST_RABBITMQ_URL` and the live-test gates. Build packaging changes with `uv build --no-sources`; CI also
imports the resulting wheel outside the checkout. Settings belong in
`pyproject.toml`, not duplicated command-line policies.

During iteration, run affected tests first. Use the full suite for coverage
claims and run long verification in CI as described in `AGENTS.md`. A targeted
run can use `--no-cov` without changing shared configuration. Inspect `pytest -ra`
skip reasons and report unrun checks accurately.

Choose evidence at the changed boundary:

- Tenant access and approval: authenticated API calls by two tenants and an admin.
- Transactions, leases, quotas and idempotency: real PostgreSQL, concurrent writers
  and restart/redelivery cases; mocks cannot prove database behavior.
- Provider adapters: captured or documented fixtures, timeouts and quota accounting;
  identify separately whether authorized live requests were tested.
- A new field in a customer answer: `tests/test_customer_confidentiality.py`.
- Calculations: read `docs/IRRADIANCE.md` and `docs/FORECAST_METHOD.md`; check units,
  missing intervals, timezone boundaries and numerical invariants using independent
  reference values.
- CI/configuration: validate syntax, execute corresponding local commands and
  inspect an actual workflow run when available.
- Before each push: search code, tests, documents, command help and templates for every
  name and text the change touches, and run the contract tests of its kind, since a stale
  pin or a missed one costs a whole hosted run: a migration, `tests/test_migration_command.py`
  and `tests/test_schema_snapshot.py`; a new module, `tests/test_import_contract.py`; a test
  file, `tests/test_suite_conventions.py`; a relation to an account,
  `tests/test_account_erasure.py`; a text column, `tests/test_vocabularies.py`; a route or
  request field, `tests/test_route_policy.py` and `tests/test_workspace_isolation.py`; a
  document, `tests/test_documentation.py`; the installer or CI,
  `tests/test_operations_contracts.py` and `tests/test_release_workflow.py`.

Review the diff and relevant callers. Check that documents naming the changed code still
hold; fix or delete in the same change. Report concrete defects and missing evidence
without mandatory review labels or extra process. Keep the handoff to the owner short
and in Turkish.
