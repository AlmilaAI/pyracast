# Dependency and code scanning

Scans in `.github/workflows/` and Dependabot keep known vulnerabilities out of production.

- Image scans block every HIGH or CRITICAL finding, fixed upstream or not, unless a dated entry with a reason in
  `deploy/image-scan-exceptions.json` accepts it; npm advisories follow the same rule in `web/audit-exceptions.json`,
  and Python advisories have no exceptions. An expired entry, or one no longer reported, also fails.
- End an image exception by pinning a base image that carries the fix and removing the entry in the same change;
  otherwise recheck it and renew it with a short end date, naming the expected fix in its reason.
- Results follow today's advisory databases, so an unchanged commit can turn red. Release re-runs only the image
  scans; a daily image rescan and a daily dependency audit report advisories published after a green run.
- An enabled Sonar quality gate is part of `CI result`; CodeQL findings stay in GitHub code scanning and gate nothing.
- Dependabot sends version updates together in one monthly pull request after a cooldown, security updates at once.
  It never moves the Python, PostgreSQL or RabbitMQ release, the Node.js major or uv: a person moves each with its
  other pins ([STACK.md](../STACK.md)).
