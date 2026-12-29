# Dependency and code scanning

Automated container, dependency, Sonar and CodeQL scans keeping known vulnerabilities and
quality regressions out of production.

## Where

- `.github/workflows/ci.yml`, `image-rescan.yml`, `dependency-audit.yml`, `codeql.yml`,
  `sonar-main.yml` — PR/queue scans, daily rescans, CodeQL and post-landing `main` Sonar.
- `.github/dependabot.yml` — monthly grouped dependency updates and immediate security PRs.
- `deploy/image-scan-exceptions.json`, `web/audit-exceptions.json` — time-bounded scan
  exceptions.
- `sonar-project.properties`, `scripts/merge_queue.py` — Sonar configuration and merge-group
  PR mapping.

## How it works

1. CI scans built images (blocking HIGH/CRITICAL findings, fixed upstream or not) and runs
   Python and npm dependency audits. Release deploys CI's scanned image archives without
   rescanning.
2. Daily `image-rescan.yml` and `dependency-audit.yml` catch advisories published after a
   green run. When `image-rescan.yml` flags `backend` or `web` while `main` is green, dispatch
   CI on `main` to rebuild and rescan, then Release. Support images (`gateway`, `postgres`,
   `rabbitmq`) rebuild when their `deploy/` folder changes or when no prior archive is found
   or downloadable.
3. When enabled, Sonar's quality gate is part of `CI result` (with one waited retry on
   transient scan errors). CodeQL (`codeql.yml`) reports to GitHub code scanning and gates
   nothing.
4. On a merge group, Sonar analyses the queue commit as its PR into `main`
   (`scripts/merge_queue.py`) because the Free plan analyses only `main` and PRs;
   `sonar-main.yml` updates `main` after landing.

## Must hold

- **Exception rules:** Python advisories allow no exceptions. Image and npm exceptions require
  a reason and expiry date (expired entries fail; image entries past their maximum horizon in
  `deploy/scan-images.sh` fail). Stale entries fail npm audit and warn in image scans. Remove
  an image exception in the same PR that pins the fixed base image.
- **Coverage boundary:** `sonar-project.properties` excludes **all** Python sources from Sonar
  coverage (`src/**/*.py`, `deploy/**/*.py`, `scripts/**`, `.agents/hooks.py`, etc.); Sonar
  measures only `web/coverage/lcov.info` (starting after `Web coverage`), while CI's `Python
  coverage` job enforces the Python coverage floor.
- **Dependabot pins:** Dependabot never bumps pinned Python, PostgreSQL, RabbitMQ, Node.js
  major or uv versions — update those manually alongside all pins ([STACK.md](../STACK.md)).
