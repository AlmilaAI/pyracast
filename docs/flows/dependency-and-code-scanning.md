# Dependency and code scanning

Scans in `.github/workflows/` and Dependabot keep known vulnerabilities out of production.

- Image scans block every HIGH or CRITICAL finding, fixed upstream or not, and the npm audit every advisory of
  any severity, unless a dated entry with a reason accepts it in `deploy/image-scan-exceptions.json` or
  `web/audit-exceptions.json`. Python advisories have no exceptions. An expired entry also fails, and so
  does an image entry dated more than 31 days ahead. An entry no longer reported fails the npm audit but only
  warns in an image scan, because the advisory ratings move back and forth.
- End an image exception by pinning a base image that carries the fix and removing the entry in the same
  change; otherwise recheck it before it expires and renew it.
- Results follow today's advisory databases, so an unchanged commit can turn red. Release scans nothing
  again: it deploys the archives CI scanned, which expire after a day. A daily image rescan and a daily
  dependency audit report advisories published after a green run.
- CI scans the gateway, PostgreSQL and RabbitMQ images that production runs, and only a change in their folder
  under `deploy/` builds new ones: end their findings there. When the daily rescan reports `backend` or `web`
  but `main` is green, dispatch CI on `main`, which rebuilds both, and, once it passed, Release.
- An enabled Sonar quality gate is part of `CI result`; CodeQL findings stay in GitHub code scanning and gate
  nothing. The CI scan step gets one waited retry when its first try fails, so a short connection fault does
  not fail the job while a failing quality gate still does.
- Sonar reads the web coverage report only, so it starts when `Web coverage` ends; `src/` and `deploy/` are
  held by the floor of `Python coverage`, and other Python counts as uncovered.
- On a merge group Sonar analyses the queue commit as its pull request into `main` (`scripts/merge_queue.py`
  reads both from the queue ref), because the organization's Free plan analyses no branch but `main`. `main`'s
  analysis follows once the commit landed (`.github/workflows/sonar-main.yml`); the pull request's analysis then
  shows the queue commit. `CI result` requires the
  scan on a merge group while Sonar is on.
- Dependabot sends version updates together in one monthly pull request after a cooldown, security updates at
  once. It never moves the Python, PostgreSQL or RabbitMQ release, the Node.js major or uv: a person moves
  each with its other pins ([STACK.md](../STACK.md)).
