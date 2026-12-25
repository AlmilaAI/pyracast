# Stack

Each part of the stack that a person pins, where the pin lives, and the outside rules that bind work on it.

| Part | Release line | Where pinned |
| --- | --- | --- |
| Python | CPython 3.15.2; uv 0.13.10 | `.python-version`, `requires-python` in `pyproject.toml`, `Dockerfile`, workflows |
| Node.js | Node.js 26 (image and CI); 26.13.0 is the local floor | base image of `web/Dockerfile`; `engines` in `web/package.json` |
| PostgreSQL | PostgreSQL 19.0 in every cluster (production, CI and development) | `deploy/postgres/Dockerfile` |
| RabbitMQ | RabbitMQ 4 | `deploy/rabbitmq/Dockerfile` |
| Gateway | Traefik 3, built with Go 1.27 | `deploy/gateway/go.mod`; `deploy/gateway/Dockerfile` |
| Infrastructure | Terraform 1.17.2 | `infra/terraform/versions.tf`, `.github/workflows/ci.yml` |
| Docker on the VM | Engine and Compose | `infra/terraform/templates/startup.sh.tftpl` |
| Forecast model weights | Chronos-3 small, 8 bits | the file name in `deploy/compose.yaml` |
| Image scanner | Trivy 0.76.2 | `deploy/scan-images.sh` |

## Moving a pin

- Lockfiles and exact pins are the source of truth; declared ranges never are. Every other Python and web
  package is pinned in its manifest or in `uv.lock` and `web/package-lock.json`, not on this page.
- Move a pin everywhere in one change (`tests/test_version_pins.py` fails while two places, this page
  included, disagree), then re-read the sources of its part below: a rule naming a version or default may no
  longer hold.
- The Python, Node.js, PostgreSQL and RabbitMQ images are pinned by digest in one Dockerfile each; anything
  else that needs one reads it through `deploy/pinned_image.py` instead of copying the reference.
- `deploy/test-broker-rollback.sh` pins the live release's broker base on its own: move it to the new base
  only after a RabbitMQ release has landed.

## Python and Django

- Keep the `uv_build` requirement a range with an upper bound that the pinned uv satisfies; otherwise uv
  builds with a `uv_build` package that `uv.lock` does not cover.
  [uv](https://docs.astral.sh/uv/concepts/build-backend/)
- Django supports Python 3.15 only from 6.1.3, so the `>=6.1.3` floor must not be lowered.
  [Django](https://docs.djangoproject.com/en/6.1/releases/6.1.3/)
- Django never deletes expired database sessions; the dispatcher's retention sweep in
  `src/pyracast/retention.py` does. [Django](https://docs.djangoproject.com/en/6.1/topics/http/sessions/)

## PostgreSQL

- Every environment runs the production minor. Moving within a major needs no dump and restore; a new major
  needs the data migrated ([DEPLOYMENT.md](DEPLOYMENT.md#operations-and-recovery),
  [local-dev-stack.md](flows/local-dev-stack.md)).
  [PostgreSQL](https://www.postgresql.org/support/versioning/)

## RabbitMQ

- The default-user environment variables create the user only on the first boot of a blank node; changing
  them later leaves the credentials on an existing data volume as they were.
  [RabbitMQ](https://www.rabbitmq.com/docs/access-control)

## Model weights

- The weights are an asset of the repository's GitHub release `chronos-3-small`, named by their SHA-256, with
  the Apache-2.0 licence beside them. A release fetches them once to the data disk
  (`deploy/chronos_weights.py`); without them it warns and goes on, and running it again fetches them.
- To replace them, upload the new file under its own SHA-256, then change the name in `deploy/compose.yaml`.
  The earlier file stays for the earlier release; delete it by hand.
- `src/pyracast/chronos/network.py` follows one version of the authors' code: a model of another build needs
  new reference answers (`tests/support/chronos_reference.py`).
- `pyracast time_chronos` tells the seconds and memory of an answer on invented numbers. Run it inside the
  running `worker` container, never while the morning forecasts are made; an `api` one-off has no weights.

## Web, files and infrastructure

- Next.js applies the CSP nonce only while rendering a request, so every page that carries it renders
  dynamically (a page with no request API calls `await connection()`): no static optimisation, ISR or CDN
  caching. [Next.js](https://nextjs.org/docs/app/guides/content-security-policy)
- XLSX text that starts with `=`, `+`, `-`, `@`, a tab or a line break can be read as a formula, so every
  text cell is written with the string type. [OWASP](https://owasp.org/www-community/attacks/CSV_Injection)
- The GitHub-to-Google workload identity condition uses the numeric `repository_id` and `repository_owner_id`
  claims, because names can be re-registered.
  [Google Cloud](https://docs.cloud.google.com/iam/docs/workload-identity-federation-with-deployment-pipelines)
- Sonar documents full Python support only up to 3.14, while `sonar-project.properties` names the
  interpreter's feature release, so read Sonar's Python findings on newer syntax with doubt.
  [Sonar](https://docs.sonarsource.com/sonarqube-cloud/analyzing-source-code/languages/python/)
