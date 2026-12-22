# Checking and landing a change

## Running the checks

- `scripts/check.py` runs Python, API schema and web static checks before pytest. Independent stages
  continue after failures. Only local runs skip web checks when `web/node_modules` is missing.
  Select stages with `--static-only`, `--tests-only`, `--changed-coverage` or pytest arguments after `--`.
- Python parts run one xdist worker per vCPU; reduce the count if jobs wait for runners.
  `scripts/pytest_shard.py` weights modules by recorded seconds (or mean time per measured test times test
  count when unmeasured), splits measured modules above the mean part load into the fewest equal pieces at or
  below it, keeps other modules whole and places pieces longest first onto the lightest part. When `Python
  coverage` reports uneven parts or missing modules, run `uv run --locked python -m scripts.refresh_test_durations`:
  it takes the table measured by the newest successful run.
- Ordinary tests have a 360 s limit (`pyproject.toml`); the `migration` marker on `test_*_migration.py` and
  `test_*_migrations.py` (`tests/conftest.py`) gives 900 s unless overridden (`timeout`, `--timeout`,
  `PYTEST_TIMEOUT`, `-o timeout=...`). The fault handler dumps stacks after 300 s.
- `tests/test_pytest_shard.py` keeps migration test modules within 5 % of total suite weight. Test a new
  migration that transforms, refuses or locks existing rows only while it is the leaf, forward-only (empty
  to predecessor to leaf on disposable PostgreSQL, no reversal tests); once production applies it, retire
  its data code, set `retired_data = True` on its `Migration` class and remove the test that only re-ran it
  in the same change.
- Python parts check `--session-timeout` between tests. In `.github/workflows/ci.yml`, budget an extra
  ordinary test and teardown in the step, then setup and uploads in the job. Respect the merge queue
  timeout below.
- Web check commands run `scripts/check_web.py` outside the project environment; after editing its header,
  relock with `uv lock --no-config --script scripts/check_web.py`. `PLAYWRIGHT_WEB_PORT=<port> npm --prefix web test`
  moves the mocked web server off port 3100 for parallel checkouts.
- In a run that can be released (a merge queue group, or a push or dispatch of `main`), `Shipped web tests` run
  the mocked browser suite against the production build in parts.
- Workers copy one migrated database and plan nested loops only: no test proves a query plan.
- A transactional teardown empties every table but keeps Django's original content types and
  permissions; other `post_migrate` receivers turn that off (`tests/database_teardown`).
- Property tests run the reproducible `gate` profile; pin a counterexample found with `explore` by `@example`.
- After an API change run `npm --prefix web run api:generate` and commit both generated files. Generation
  fails on any schema warning, so a new view declares its serializer or `@extend_schema`. The allauth routes
  under `/api/auth/` are outside the schema and typed by hand in `web/src/lib/auth-api.ts`.

## Landing a pull request

- A draft pull request runs no CI and its required `CI result` fails; mark it ready to run the checks.
- The `main` ruleset in the GitHub repository settings, which has no bypass, requires a pull request,
  `CI result` from GitHub Actions, linear history and a merge queue. It takes only a squash merge with the pull
  request title as subject and no body; auto-merge stays off. Strict checks (branch up to date) stay off: the
  queue tests the exact commit that lands.
- The squash queue requires every entry to pass its own checks (`ALLGREEN`). It builds 5 entries
  concurrently, so parts may wait for runners. It merges 1 to 5 without waiting. The longest chain of
  job limits plus 15 min for runner pickup must fit the 90 min check timeout. GitHub removes entries
  that report nothing by then.
- One coordinator lands ready PRs whose `CI result` passed via GraphQL `enqueuePullRequest` with
  `expectedHeadOid` set to the reviewed head, without updating the branch first. The queue tests each entry
  stacked on earlier ones, Sonar included while enabled; `main` advances only on green runs. `CI result` runs
  on every outcome and fails if any required job failed or was cancelled.
- A tree is proven once. A queue group whose tree the pull request's own run passed reuses that run and only
  builds and checks the release images, tests the shipped web and runs Sonar. The run must be the newest of the
  queued head in this repository, its first attempt, complete, green and at most 12 hours old. A push of `main`
  reuses the queue run ([release-pipeline.md](release-pipeline.md)). What runs in full: a pipeline change, a
  manual dispatch, a group whose tree no run tested (`main` moved, or several pull requests) and any missing,
  failed or unreadable proof.
- A failed or cancelled queue run drops that entry, leaves `main` unchanged and rebuilds entries behind it.
  Fix the branch if the failure is its own, and re-enqueue only after its PR run passes and Sonar re-scans
  its head (the queue scan replaced the PR's).
- Nothing waits for an earlier entry's push run or Release: landing before a release ends skips its deploy,
  and a grouped commit deploys with the group's head ([release-pipeline.md](release-pipeline.md)). Enqueue
  a PR needing an earlier one deployed only after that release ends.
- After a failed release, stop enqueueing; entries already queued still land, and while production is blocked
  their automatic releases install nothing. Land only what its recovery in
  [DEPLOYMENT.md](../DEPLOYMENT.md#a-release-that-fails-during-maintenance) calls for: a release that starts
  on a blocked host and fails never restarts the previous one.
- The way back is the earlier ruleset (strict checks on, no merge queue rule) and a direct squash of an
  up-to-date branch whose `CI result` passed; every push of `main` then runs in full, because no merge queue
  run proves it.
