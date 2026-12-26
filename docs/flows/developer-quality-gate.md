# Checking and landing a change

## Running the checks

- `scripts/check.py` runs Python, API schema and web static checks before pytest. Only local runs skip web
  checks when `web/node_modules` is missing. The static web checks run the Node coverage gate for
  `web/content-tools/`. The browser and running site supply application coverage.
- Each hosted Python part imports only the modules it runs. When `Python coverage`
  reports uneven parts or missing modules, run `uv run --locked python -m scripts.refresh_test_durations`.
- Ordinary tests have a 360 s limit (`pyproject.toml`); the `migration` marker on `test_*_migration.py` and
  `test_*_migrations.py` (`tests/conftest.py`) gives 900 s unless overridden.
- `tests/test_pytest_shard.py` keeps migration test modules within 5 % of total suite weight. Test a new
  migration as [writing-tests](../../.agents/skills/writing-tests/SKILL.md) says; once production applies
  it, the next change deletes that test.
- Python parts check `--session-timeout` between tests: leave an ordinary test and teardown in the step
  limit, setup and uploads in the job's. Limits let a machine three times slower than usual finish, other
  long jobs 2.5 times.
- Every Sunday the Python suite also runs at 00:20, 09:20 and 23:50 Istanbul time
  (`.github/workflows/time-of-day.yml`, 00:20 five days ahead), gating nothing: repair what a red run names.
- Web check commands run `scripts/check_web.py` outside the project environment; after editing its header,
  relock with `uv lock --no-config --script scripts/check_web.py`. `PLAYWRIGHT_WEB_PORT=<port> npm --prefix web test`
  moves the mocked web server off port 3100 for parallel checkouts.
- Only a run that can be released tests the production web build with the mocked browser suite
  (`Shipped web tests`).
- Workers copy one migrated database, reach the server past Docker's published port and plan nested
  loops in the written order only: no test proves a query plan.
- A transactional teardown empties every table but keeps Django's original content types and
  permissions; other `post_migrate` receivers turn that off (`tests/database_teardown`).
- Property tests run the reproducible `gate` profile; pin a counterexample found with `explore` by `@example`.
- After an API change run `npm --prefix web run api:generate` and commit both generated files. Generation
  fails on any schema warning, so a new view declares its serializer or `@extend_schema`. The allauth routes
  under `/api/auth/` are outside the schema and typed by hand in `web/src/lib/auth-api.ts`.

## Landing a pull request

- Each push to a draft pull request runs the static gate and the changed test modules and browser specs
  (`.github/workflows/draft.yml`). `CI result` fails until the pull request is ready and runs in full.
- The `main` ruleset on GitHub, which has no bypass, requires a pull request, `CI result` from GitHub
  Actions, linear history and a merge queue. It takes only a squash merge with the pull request title as
  subject and no body. Auto-merge and strict checks stay off: the queue tests the exact commit that lands.
- The squash queue requires every entry to pass its own checks (`ALLGREEN`), builds 5 entries concurrently
  and merges 1 to 5 without waiting. The longest chain of job limits plus 15 min for runner pickup must fit
  the 90 min check timeout, after which GitHub removes an entry.
- One coordinator lands ready PRs whose `CI result` passed via GraphQL `enqueuePullRequest` with
  `expectedHeadOid` set to the reviewed head, without updating the branch first. The queue tests each entry
  stacked on earlier ones.
- A tree is proven once, by a full pull request run, green at its first attempt and at most 12 hours old. A
  later run of that pull request on the same tree only checks the tree and runs Sonar. A queue group on it
  only builds and checks the release images, tests the shipped web and runs Sonar. A push of `main` reuses
  the queue run ([release-pipeline.md](release-pipeline.md)). What runs in full: a manual dispatch, a queue
  group on a tree no run tested (`main` moved, or a group of several pull requests) and any doubtful proof,
  whose reason the first job logs. A change to the pipeline is judged by its own jobs like any other, so its
  review is the guard against a weakened gate.
- A failed or cancelled queue run drops that entry and rebuilds those behind it. Re-enqueue only after its
  PR run passes and Sonar re-scans its head (the queue scan replaced the PR's).
- CI runs `main` once at a time: a landing waits for the run in progress and replaces the waiting one. A
  replaced or grouped commit deploys with the newer one. Rerun only the run of the newest commit: an older
  one would replace it while it waits. Enqueue a PR needing an earlier one deployed only after that release
  ends.
- After a failed release, stop enqueueing; entries already queued still land, and while production is blocked
  their automatic releases install nothing. Land only what its recovery in
  [DEPLOYMENT.md](../DEPLOYMENT.md#a-release-that-fails-during-maintenance) calls for: a release that starts
  on a blocked host and fails never restarts the previous one.
- Without the merge queue, turn strict checks on and squash an up-to-date branch whose `CI result` passed;
  every push of `main` then runs in full.
