# Checking and landing a change

## Running the checks

- `scripts/check.py` runs Python, API schema and web static checks before pytest. Independent stages
  continue after failures. Only local runs skip web checks when `web/node_modules` is missing.
  Select stages with `--static-only`, `--tests-only`, `--changed-coverage` or pytest arguments after `--`.
- Python parts run one xdist worker per vCPU. Reduce the part count if jobs wait for runners.
  `scripts/pytest_shard.py` weights each collected module by its recorded seconds, or by the mean
  time per measured test multiplied by its test count when unmeasured, and takes the mean part load
  from those collected weights divided by the part count. Measured modules above that mean are
  divided into the fewest equal-share pieces at or below it; other measured modules and unmeasured
  modules stay whole; all pieces are placed longest first onto the lightest part. When
  `Python coverage` reports uneven parts or missing modules, refresh
  `tests/support/test-durations.json` from a passing run's `test-durations` artifact.
- Ordinary tests have a 360 s limit in `pyproject.toml`. In `tests/conftest.py`, the `migration` marker on
  `test_*_migration.py` and `test_*_migrations.py` modules gives each test 900 s unless it has its own
  `timeout` marker or you set `--timeout`, `PYTEST_TIMEOUT` or `-o timeout=...`. The fault handler dumps
  stacks after 300 s.
- Python parts check `--session-timeout` between tests. In `.github/workflows/ci.yml`, budget an extra
  ordinary test and teardown in the step, then setup and uploads in the job. Respect the merge queue
  timeout below.
- The web package's check commands run `scripts/check_web.py` as a locked script outside the project
  environment; after a change to its header, relock with `uv lock --no-config --script scripts/check_web.py`.
  `PLAYWRIGHT_WEB_PORT=<port> npm --prefix web test` moves the mocked suite's web server off port 3100, so two
  checkouts can run it at once.
- A transactional test's teardown empties every table but keeps the content types and permissions while
  they are as Django created them; any other `post_migrate` receiver turns that off
  (`tests/database_teardown`).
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
- One coordinator lands. It adds a ready pull request of this repository whose `CI result` passed to the queue
  by GraphQL `enqueuePullRequest` with `expectedHeadOid` set to the reviewed head, and never updates the
  branch first. The queue runs the full gate, Sonar included while it is on, on the entry built on top of the
  entries ahead of it; `main` advances only to commits whose run passed. `CI result` runs on every outcome and
  fails when a job it needs failed or was cancelled.
- A queue run that fails or is cancelled removes its entry and leaves `main` unchanged; the entries behind it
  are rebuilt without it. Fix the branch if the failure is its own, and enqueue it again only after its pull
  request run passed and Sonar analysed its head again: the queue's analysis replaced that pull request's.
- Nothing waits for an earlier entry's push run or Release: a landing before the previous release ends skips
  that release's deploy, and a commit landed inside a group is deployed by the Release of the group's head
  ([release-pipeline.md](release-pipeline.md)). Enqueue a pull request that needs an earlier one deployed only
  after that one's release has ended.
- After a failed release, stop enqueueing; entries already queued still land, and while production is blocked
  their automatic releases install nothing. Land only what its recovery in
  [DEPLOYMENT.md](../DEPLOYMENT.md#a-release-that-fails-during-maintenance) calls for: a release that starts
  on a blocked host and fails never restarts the previous one.
- The way back is the earlier ruleset (strict checks on, no merge queue rule) and a direct squash of an
  up-to-date branch whose `CI result` passed; every push of `main` then runs in full, because no merge queue
  run proves it.
