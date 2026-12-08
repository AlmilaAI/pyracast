# Scan code, dependencies and images

GitHub Actions runs the scans: CI on every push to `main`, a ready pull request, a merge queue group for `main` and manual dispatch, Sonar main after CI on proven landings, CodeQL code scanning on pushes to `main`, ready pull requests targeting `main` and weekly, Release again for the images it publishes, and a daily rescan of the release images. Dependabot opens monthly update pull requests that go through the same CI. A red scan required by `CI result` fails it, which keeps Release from deploying and blocks the merge under the [landing rule](developer-quality-gate.md#landing-a-pull-request). No scan result is stored or shown anywhere in the product.

## Entry points

- No screen, endpoint, table or application permission. Actors: CI, the code scanning workflow, the release workflow, the rescan workflow, Dependabot and a developer.
- `.github/workflows/codeql.yml` job `analyze` ("CodeQL Advanced"; push to `main`, ready pull request targeting `main`, weekly schedule): one matrix entry per language (`actions`, `javascript-typescript`, `python`, each `build-mode: none`) runs `github/codeql-action` `init` and `analyze` and uploads its results to GitHub code scanning under `/language:<language>`.
- The CI and daily `audit` jobs run on `ubuntu-slim`. The Python audit needs the locked environment and exported requirements. The npm audit needs Node and runs `uv run --no-config --locked --no-build --script scripts/npm_audit.py web`: the script's inline metadata and `scripts/npm_audit.py.lock` pin the interpreter and an empty dependency list, so neither the project environment nor its settings take part. After changing that metadata, relock with `uv lock --no-config --script scripts/npm_audit.py`. A failure specific to either toolchain leaves the other audit eligible.
- `.github/workflows/ci.yml` job `deployment`, step "Scan every image; block every high or critical vulnerability": `deploy/scan-images.sh` for the backend, web, gateway, RabbitMQ and PostgreSQL images, which ends in `deploy/check_image_scans.py`.
- `.github/workflows/ci.yml` job `sonar` with `sonar-project.properties`: Sonar quality gate over Python, TypeScript, deployment code and Dockerfiles, only when `vars.SONAR_ENABLED == 'true'`. A push to `main` and a merge group need both coverage closers green. A pull request run also analyses a red run when each closer succeeded or still uploaded its report. On a merge group the scan analyses the queue commit as the queued pull request into `main` (`scripts/merge_queue.py` reads the pull request number and the queue branch from `GITHUB_REF`), because the organization's Free plan analyses no branch but `main`; `main`'s analysis stays as it was, and the pull request's analysis and decoration then show the queue commit. `CI result` requires it there while Sonar is on.
- `.github/workflows/sonar-main.yml` job `sonar` inspects completed same-repository pushes to `main` from `ci.yml`. It analyses a proven landing with the reports of the merge queue run that tested the same commit. Routing runs from a sparse checkout of the workflow revision in `routing/`. The analysis checks out the landed commit with full history into a new repository at the workspace root, because a checkout into the sparse repository would keep its patterns. The workflow runs independently of Release.
- `.github/workflows/release.yml` job `scan`: downloads the CI image archives, verifies and loads them and runs `deploy/scan-images.sh` again before job `deploy` authenticates to the cloud. Job `authorize` (`deploy/release_authorization.py`) accepts a CI run only when its `CI result` job succeeded.
- `.github/workflows/image-rescan.yml` job `rescan` ("Image rescan", daily and on dispatch): with the repository variable `GCP_IMAGE_RESCAN` (Terraform's `image_rescan_setting`, read by `deploy/image_rescan.py`) it logs in to the registry with a read-only workload identity and scans the five deployed `production` images; without it, it rebuilds the five images from `main` and scans those. The log names what it judged: one line per image with the registry digest of a pulled image or the image ID of a built one.
- `.github/dependabot.yml`: six ecosystems (uv, github-actions, docker with five directories, gomod, terraform, npm) in one multi-ecosystem group `dependencies`, so version updates arrive together in one pull request a month (05:00 Europe/Istanbul); security updates stay separate and immediate. Each entry keeps a cooldown (5 days; 14 for uv and npm majors). The docker entry ignores every version update of `python`, `postgres` and `rabbitmq`, whose exact releases a person moves with their other pins (same-tag digest refreshes still arrive), the `node` major and `astral-sh/uv`. The other ignores are `uv-build`, `typescript` 6 and later, and `pika` 1.5 and later (also capped in `pyproject.toml`), because pika 1.5 deprecates the `BlockingConnection` that Dramatiq calls; the ignore and the cap are lifted once a Dramatiq release no longer calls it.
- Static checks runs Ruff with the Bandit rules (`S` in `pyproject.toml`, `S101` allowed in tests).
- Qodana is local-only (no workflow, script or hook runs it): `qodana scan --config qodana.yaml` for Python and `qodana scan --only-directory web --config qodana-js.yaml` for `web/`, both native, both failing on a critical or high finding, with `QODANA_TOKEN` in the environment. The web configuration adds the defect inspections that ESLint, the type check and knip do not cover; layout and naming stay with the formatter and ESLint. A developer runs the README `pip-audit` commands or `bash deploy/scan-images.sh BACKEND_IMAGE WEB_IMAGE GATEWAY_IMAGE POSTGRES_IMAGE RABBITMQ_IMAGE`.

## Sequence

```mermaid
flowchart TD
  trig["push, ready pull request, dispatch"] --> aud["audit on slim: pip-audit and npm audit"]
  trig --> web["Web parts and coverage closer"]
  trig --> static["Static checks runs Ruff S rules"]
  trig --> py["Python parts and coverage closer"]
  trig --> dep["deployment: build 5 images, load, scan"]
  dbot["Dependabot: one monthly group"] -->|"opens PR"| trig
  cq["codeql.yml: main push, ready PR, weekly"] --> cqa["analyze per language, results to code scanning"]
  dep --> ss["scan-images.sh: Trivy JSON for all five images"]
  ss --> chk{"check_image_scans.py"}
  chk -->|"identity, inventory, unaccepted HIGH or CRITICAL finding, or exception problem"| red["job fails"]
  py -->|"coverage.xml"| son
  web -->|"combined lcov.info"| son{"sonar: enabled, eligible branch or pull request"}
  son -->|"runs"| qg["quality gate, wait up to 300 s"]
  son -->|"skipped: off, fork, Dependabot, proven landing or a missing report"| skip["no analysis in CI"]
  aud --> ok["CI result green"]
  chk --> ok
  qg --> ok
  py --> ok
  static --> ok
  web --> ok
  finished["CI completes for a push to main"] -->|"merge queue proof, still current"| sm["Sonar main: verify proof, stage both reports, check tip, analyse"]
  ok -->|"workflow_run or early dispatch, GCP_DEPLOY_ENABLED"| auth["Release authorize: CI result job success"]
  auth --> rs["scan: download, verify and load CI archives, scan-images.sh"]
  rs -->|"finding"| stop["release stops, nothing published"]
  rs --> pub["deploy: publish exact CI images to Artifact Registry, deploy over IAP"]
  daily["Image rescan, daily"] --> ss2["scan-images.sh on the deployed production digests, or on images rebuilt from main"]
  ss2 -->|"finding"| red2["rescan run fails"]
```

## Data

No database table is read or written. Artifacts:

| Artifact | R/W | What |
| --- | --- | --- |
| `audit-requirements.txt` | W (CI, git-ignored) | Fully pinned export of every group and extra, input to `pip-audit` |
| `coverage.xml`, `web/coverage/lcov.info` | W then R | Produced by the Python and web closing jobs. CI Sonar downloads its own run's reports by artifact ID. Sonar main downloads the proving run's reports by ID, requires matching digests and streams only the expected report from each archive into the paths in `sonar-project.properties`. The LCOV contains `web/src` and the console scripts in `src/pyracast/regions/static/pyracast`, with paths relative to the repository root. |
| `compose.json`, `<service>.json`, `<service>.image` in a temp dir; Docker volume `pyracast-trivy-<run>-<pid>` | W then R | Resolved compose file, Trivy report and image id per image, Trivy DB cache; all removed by the `scan-images.sh` trap |
| Artifact `release-images-<sha>-<attempt>` | W (CI `deployment`), R | Release `scan` and `deploy` read the CI image archives; job `cleanup` deletes the artifact only after `deploy` succeeds |

## Authorization

- Both Sonar jobs use `scripts/sonar_configuration.py` to validate the `SONAR_TOKEN` secret and the `SONAR_PROJECT_KEY` and `SONAR_ORGANIZATION` variables. CI Sonar skips fork pull requests and `dependabot[bot]` runs. Sonar main uses `contents: read` for checkout and the current ref and `actions: read` for CI attempts, the merge queue proof and artifacts. Only validation and the scanner receive the Sonar token, after the same-repository trigger and landing checks.
- Release: `authorize` runs only with `vars.GCP_DEPLOY_ENABLED == 'true'` on `main` after a successful CI `workflow_run` or a dispatch, and accepts only the current `main` SHA with a successful `push`/`workflow_dispatch` `ci.yml` run of this repository whose `CI result` job passed, and one unexpired image artifact. `scan` holds read permissions only and no cloud credential; `deploy` runs in environment `production` with a workload-identity token.
- Rescan: only the read-only registry identity named by `GCP_IMAGE_RESCAN`; a run without the variable has no cloud access. The workflow declares `cache-mode: none`, so it has no cache access either.
- Code scanning: the workflow token reads contents only; job `analyze` adds `security-events: write` for the upload, and the checkout keeps no credential (`persist-credentials: false`).

## Failure paths

| Condition | Result |
| --- | --- |
| Any Python advisory in any group or extra, or a pin pip-audit cannot collect (`--strict`) | Job `audit` fails |
| An npm advisory (any severity, dev dependencies included) that `web/audit-exceptions.json` does not accept for its package, an exception without a reason, past its expiry date or no longer reported, a malformed file or report, an exception with a date not in canonical `YYYY-MM-DD` form or a blank advisory or package, or a second exception for the same advisory and package | `npm_audit.py` prints each advisory and exception failure and exits 1; a malformed file, report or exception (bad date, blank field, duplicate) stops it at once with an error |
| An image has a HIGH or CRITICAL finding, fixed or not, that `deploy/image-scan-exceptions.json` does not accept for exactly that service, id and package until the end date (UTC day) | `check_image_scans.py` prints every unaccepted finding and exits "Image scan gate failed: N high or critical findings and M exception problems."; CI `deployment`, Release `scan` or the rescan fails |
| Exception without a reason, expired, no longer reported, malformed, duplicated or the file missing | Same gate, "Image scan gate failed: ..." |
| A finding whose `VulnerabilityID` or `PkgName` is not text | The gate fails with "Image scan gate failed: `<service>`: `<field>` of a finding is not text." |
| Report is for another or non-`sha256:` image id, has no OS family, an empty `Results` list or no packages, or a service report is missing | Same gate: "scan does not match the selected immutable image", "image inventory is missing" or "package inventory is missing" |
| Report without a `Results` or `Metadata` key | Same gate, naming the missing key ("Image scan gate failed: 'Results'") |
| Wrong argument count, Compose config error, an image reference `jq` cannot read from the rendered Compose file, or a Trivy error | `scan-images.sh` exits non-zero under `set -e` (usage: exit 2) before the checker runs |
| Sonar quality gate red or timeout (300 s) | In CI, `sonar` fails and `authorize` finds no passing `CI result`. In Sonar main, the follow-up fails independently of the release. |
| `SONAR_ENABLED` is unset or off | CI skips `sonar`. Sonar main logs a notice and skips analysis. |
| Sonar skipped or red on a merge group while `SONAR_ENABLED` is `true` | `CI result` fails and the entry leaves the merge queue. |
| The merge group's ref is not `refs/heads/gh-readonly-queue/main/pr-<number>-<commit>` | "Not a merge queue ref of main: {ref}"; the Sonar job fails before the scanner runs. |
| Tests failed in a pull request run and both closers uploaded their reports | `sonar` runs and its summary reads "Sonar used coverage measured while {n} tests failed." The failed closers keep `CI result` red, so the run never proves a landing. A closer without a report leaves `sonar` not run. |
| Sonar enabled but a required setting is missing | The shared check names the missing settings and fails the Sonar job in either workflow. |
| Cancelled CI attempt or superseded landing | Sonar main logs a notice and skips analysis. |
| Sonar main fails during proof, report preparation or scanning | Check the logs and Sonar's background tasks or activity for the SHA. If Sonar has not accepted the analysis, rerun the failed Sonar main workflow while the commit is still the tip and the reports are live. If Sonar accepted it, use the recorded result and fix findings in a later change. |
| `CI result` job missing or not `success` at authorize | "The CI result job of CI run N did not pass" |
| A CodeQL analysis fails or exceeds 30 minutes | That language's job fails (the others still run, `fail-fast: false`); CI and Release do not read it |

## Rules and invariants

- Image scan exceptions exist only as entries of `deploy/image-scan-exceptions.json` (`service`, `vulnerability`, `package`, `reason`, `expires`), which `check_image_scans.py` reads from the `deploy/` tree mounted beside it; Trivy keeps `--ignore-unfixed=false` and `--ignorefile /dev/null`, and no `.trivyignore` is tracked. Every accepted finding is printed with its end date and each service line reads `HIGH/CRITICAL=N, accepted=N`. Trivy itself never sets a failing exit code; the Python checker is the gate, and it trusts Trivy's `--severity` filter. npm advisories follow the same discipline in `web/audit-exceptions.json`.
- End an image exception by pinning a base digest that carries the fixed package and removing its entries in the same commit. If a fixed digest is unavailable, renew the exceptions in one pull request. Recheck each reason against the current images and set an expiry within six weeks of the recheck. Name the fixed upstream version and the date a fixed base is expected, or state that no fix is published yet.
- A scan only counts for the image it names: `scan-images.sh` scans each image by the id of the image the release built (`docker image inspect`), pulls nothing, and the checker compares `Metadata.ImageID` with the recorded id. CI and Release scan the archives they built or downloaded; the rescan pulls the deployed tags itself before the script runs.
- Results depend on today's advisory databases, so an unchanged SHA can turn red. Release re-runs only the image scans: a Python or npm advisory published after the green CI run does not stop the release, and the daily rescan reports image advisories published after a deploy.
- CodeQL skips drafts and cancels analysis when a pull request is converted to draft. It runs once per ref (`concurrency` group `codeql-<ref>`): a newer run cancels an older one except on `main`, where runs queue. Its findings live in GitHub code scanning.
- Release authorizes by the display name `CI result` (and names a few other CI jobs). Renaming a job in `ci.yml` breaks authorization until `deploy/release_authorization.py` is changed.
- Trivy is pinned once, as an image digest in `deploy/scan-images.sh`; `tests/test_version_pins.py` checks every location of each pinned version, image digest and action commit. No Dependabot entry covers shell scripts.
- A merge group's analysis is a pull request analysis into `main`, whose new code is what the queue commit changes relative to `main`: its entry and the entries ahead of it. It replaces the pull request run's analysis of that pull request, so a pull request removed from the queue is enqueued again only after its own run analysed its head again (`sonar_proof.sh pr` requires the analysis of the head).
- Sonar analyses `src`, `scripts`, `deploy`, `infra`, both Dockerfiles, `.agents/hooks.py`, `.github`, `web/src` and `web/testing`. Coverage comes from the full reports of the two closing jobs, including browser coverage for `web/src` and the console JavaScript under `src`. The scanner's coverage exclusions include `scripts`, `.agents/hooks.py`, `.github` and `web/testing`.
- Eligible Sonar main jobs share one concurrency group and queue without cancelling the running job. Sonar main checks the live `main` tip before routing and again immediately before launching the scanner. On a CI rerun, an earlier qualifying, non-cancelled proof attempt keeps ownership through its Sonar main run. An earlier in-CI Sonar job that succeeded or failed also owns the analysis.

## Tests

- `tests/test_image_scans.py` pins `check_image_scans` and the script text: five images, no pull, no ignore file, every finding and report defect, and every exception rule (exact match, end date, reason, unneeded, malformed, duplicate, missing file).
- `tests/test_npm_audit.py`: advisory identity, exceptions by package, expiry, reason and removal, malformed files and reports, npm statuses. `tests/test_release_workflow.py` pins that the audit step runs the locked script without project settings, environment or build.
- `tests/test_version_pins.py`: one version, digest and action commit everywhere; the Python, RabbitMQ and Node.js images read from their Dockerfiles by every consumer, Node.js setup taking the release its preceding step read, release lines in `docs/STACK.md`; Dependabot coverage, cooldown, the one monthly group and the ignores with their reasons. `tests/test_release_workflow.py` and `tests/test_release_authorization.py`: the release `scan` job, the rescan workflow, authorization by `CI result`, every workflow's actions pinned by commit and its calls within its job's permissions (the CodeQL upload included).
- CI validates the workflows and shell scripts (`actionlint`, `shellcheck deploy/*.sh` in job `deployment`).
- `tests/test_ci_artifacts.py` pins the Sonar identity and report paths. `tests/test_merge_queue.py` pins the pull request and queue branch read from a merge group's ref and every ref it refuses; `tests/test_release_workflow.py` pins the merge group's pull request analysis. `tests/test_sonar_main.py` runs routing from the workflow's sparse checkout, replays the checkout action's git commands for both checkouts to show the analysed tree is complete, and covers report selection, staging and the workflow boundary. `tests/test_sonar_configuration.py` covers the shared validation outcomes.
- `tests/test_suite_conventions.py` checks both Qodana configurations, including the web inspection profile and standalone ESLint gate.
- Gaps: `scan-images.sh` and the rescan workflow's scan steps are checked by text only. No Playwright test applies.
