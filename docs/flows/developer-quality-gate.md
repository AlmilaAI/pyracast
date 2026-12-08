# Checking and landing a change

The local gate `scripts/check.py` and the CI workflow `.github/workflows/ci.yml` decide whether a change may
land.

## Running the checks

- Stages, skips and modes: `scripts/check.py` runs the Python static stages, the API schema and web static
  stages, then pytest, and finishes every independent stage after a failure. Locally it skips the web stages
  when `web/node_modules` is missing; CI never does. `--static-only`, `--tests-only`, `--changed-coverage` and
  pytest arguments after `--` select parts.
- CI's Python test parts run one xdist worker per vCPU of the hosted runner, and their number is sized to the
  organization's concurrent-job cap on GitHub Actions: if runs start to wait for runners, lower it.
- Property tests run the reproducible `gate` profile; pin a counterexample found with `explore` by `@example`.
- After an API change run `npm --prefix web run api:generate` and commit both generated files. Generation
  fails on any schema warning, so a new view declares its serializer or `@extend_schema`. The allauth routes
  under `/api/auth/` are outside the schema and typed by hand in `web/src/lib/auth-api.ts`.

## Landing a pull request

- A draft pull request runs no CI and its required `CI result` fails; mark it ready to run the checks.
- The `main` ruleset in the GitHub repository settings, which has no bypass, takes only a squash merge, with
  the pull request title as subject, of a branch up to date with `main` whose `CI result` passed.
- A merge before the previous release ends skips that release's deploy
  ([release-pipeline.md](release-pipeline.md)). After a failed release, land only what its recovery in
  [DEPLOYMENT.md](../DEPLOYMENT.md#a-release-that-fails-during-maintenance) calls for: a release that starts
  on a blocked host and fails never restarts the previous one.
