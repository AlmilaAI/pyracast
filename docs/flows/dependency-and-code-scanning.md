# Dependency and code scanning

Scans in `.github/workflows/` and Dependabot keep known vulnerabilities out of production.

- Image scans block every HIGH or CRITICAL finding, fixed upstream or not, and the npm audit every advisory of
  any severity, unless a dated entry with a reason accepts it in `deploy/image-scan-exceptions.json` or
  `web/audit-exceptions.json`. Python advisories have no exceptions. An expired entry, or one no longer
  reported, also fails.
- End an image exception by pinning a base image that carries the fix and removing the entry in the same
  change; otherwise recheck it before it expires and renew it.
- Results follow today's advisory databases, so an unchanged commit can turn red. Release re-runs only the
  image scans; a daily image rescan and a daily dependency audit report advisories published after a green
  run.
- An enabled Sonar quality gate is part of `CI result`; CodeQL findings stay in GitHub code scanning and gate
  nothing. The CI scan step gets one waited retry when its first try fails, so a short connection fault does
  not fail the job while a failing quality gate still does.
- On a merge group Sonar analyses the queue commit as its pull request into `main` (`scripts/merge_queue.py`
  reads both from the queue ref), because the organization's Free plan analyses no branch but `main`. `main`'s
  analysis stays as it was; the pull request's analysis then shows the queue commit. `CI result` requires the
  scan on a merge group while Sonar is on.
- Dependabot sends version updates together in one monthly pull request after a cooldown, security updates at
  once. It never moves the Python, PostgreSQL or RabbitMQ release, the Node.js major or uv: a person moves
  each with its other pins ([STACK.md](../STACK.md)).
