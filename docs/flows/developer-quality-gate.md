# Checking and landing a change

Local and hosted verification gates and the merge-queue rules for landing pull requests on
`main`.

## Where

- `scripts/check.py`, `scripts/check_web.py`, `scripts/refresh_test_durations.py` — full/focused
  local gate, standalone web checker and Python shard duration balancer.
- `tests/settings.py`, `tests/conftest.py`, `tests/database_teardown/`,
  `tests/test_pytest_shard.py` — test DB planner settings, markers, teardown and migration
  weight cap.
- `.github/workflows/draft.yml`, `.github/workflows/ci.yml`,
  `.github/workflows/time-of-day.yml` — draft, full PR/queue and scheduled Istanbul-time CI.
- `deploy/release_authorization.py` (`PULL_REQUEST_PROOF_HOURS`) — PR-proof reuse window.

## How it works

1. `scripts/check.py` runs Python, OpenAPI schema and web static checks before pytest (local
   runs skip web when `web/node_modules` is absent; web static checks include Node coverage
   for `web/content-tools/`). Hosted Python shards import only their assigned modules.
2. Test workers copy one migrated database (locally reused across runs when all schema inputs
   match; CI builds a fresh one per run; `tests/database_teardown` empties tables while
   keeping Django's original content types and permissions). `tests/settings.py` disables hash
   and merge joins and fixes join order for small test tables, so tests never prove query plans.
3. Both `.github/workflows/ci.yml` and `draft.yml` wrap the main checkout's `git fetch` in a
   40 s timeout inside a 3-minute checkout step so stalled fetches fail fast and retry within
   step bounds.
4. Weekly `.github/workflows/time-of-day.yml` runs Python tests at three Istanbul clocks
   (non-gating; fix any failure it reports).

## Must hold

- **Test timeouts and sharding:** `pyproject.toml` sets ordinary timeouts and
  `tests/conftest.py` applies the longer `migration` timeout; `tests/test_pytest_shard.py`
  caps migration test weight. Delete temporary
  migration tests once production applies the migration
  ([writing-tests](../../.agents/skills/writing-tests/SKILL.md)). Rebalance uneven shards with
  `uv run --locked python -m scripts.refresh_test_durations`.
- **Schema and web tooling:** after any API change, run `npm --prefix web run api:generate`
  and commit both generated files (schema warnings fail; `/api/auth/` stays hand-typed in
  `web/src/lib/auth-api.ts`). After editing `scripts/check_web.py`'s header, relock with
  `uv lock --no-config --script scripts/check_web.py`. Use `PLAYWRIGHT_WEB_PORT=<port>` for
  parallel checkouts. Pin Hypothesis `explore` counterexamples with `@example`.

## Landing a pull request

- Draft PR pushes run static checks plus changed test modules and browser specs (`draft.yml`);
  `CI result` fails until the PR is ready and passes a full run.
- `main`'s ruleset (no bypass) requires a PR, `CI result`, linear history and squash merge
  via the merge queue (PR title as subject, no body; auto-merge and strict checks stay off).
- Enqueue ready passing PRs via GraphQL `enqueuePullRequest` with `expectedHeadOid` set to the
  reviewed head without updating the branch first.
- A merge-group run reuses a ready PR's full run when the tree matches, the run belongs to
  this repo, is newest for head, passed all jobs with Sonar on first attempt, is within
  `PULL_REQUEST_PROOF_HOURS` (`deploy/release_authorization.py`) and still has its images
  ([release-pipeline.md](release-pipeline.md)). Otherwise (moved `main`, grouped PRs, forks,
  Dependabot, manual dispatch, doubtful proof) it runs in full.
- Failed/cancelled queue entries are dropped; re-enqueue only after the PR run passes and
  Sonar re-scans head. Stop enqueueing after a failed release until recovery completes
  ([DEPLOYMENT.md](../DEPLOYMENT.md#a-release-that-fails-during-maintenance)).
