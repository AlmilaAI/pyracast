# Stack

Pinned stack components, pin locations and external compatibility constraints. Pin parity is enforced by `tests/test_version_pins.py`; Dependabot config lives in `.github/dependabot.yml`.

| Part | Release line | Where pinned |
| --- | --- | --- |
| Python | CPython 3.15.2; uv 0.13.10 | `.python-version`, `pyproject.toml`, `Dockerfile`, workflows |
| Node.js | Node.js 26 (image and CI); 26.13.0 is the local floor | `web/Dockerfile`, `engines` in `web/package.json` |
| PostgreSQL | PostgreSQL 19.0 in every cluster (production, CI and development) | `deploy/postgres/Dockerfile` |
| RabbitMQ | RabbitMQ 4 | `deploy/rabbitmq/Dockerfile` |
| Gateway | Traefik 3, built with Go 1.27 | `deploy/gateway/go.mod`, `deploy/gateway/Dockerfile` |
| Infrastructure | Terraform 1.17.2 | `infra/terraform/versions.tf`, `.github/workflows/ci.yml` |
| Docker | Engine and Compose | `infra/terraform/templates/startup.sh.tftpl`, `deploy/test-boot.sh`, `.github/workflows/ci.yml` |
| Image scanner | Trivy 0.76.2 | `deploy/scan-images.sh` |

## Moving a pin

- Lockfiles (`uv.lock`, `web/package-lock.json`) and exact pins are the source of truth, never declared ranges.
- Move every location of a pin in one change (`tests/test_version_pins.py` catches drift), then recheck the constraints below.
- Python, Node.js, PostgreSQL and RabbitMQ images pin by digest in one Dockerfile each; other consumers read them via `deploy/pinned_image.py`.
- `deploy/test-broker-rollback.sh` pins the live release's broker base independently; advance it only after a RabbitMQ upgrade has landed.

## Compatibility constraints

- **Python & Django**:
  - Keep `uv_build` upper-bounded to what pinned `uv` satisfies so builds stay inside `uv.lock` ([uv](https://docs.astral.sh/uv/concepts/build-backend/)).
  - Django supports Python 3.15 from `>=6.1.3`; never lower that floor ([Django](https://docs.djangoproject.com/en/6.1/releases/6.1.3/)).
  - System-Python host/CI scripts listed in `pyproject.toml` `[tool.ruff.per-file-target-version]` (enforced by `tests/test_deployment_helpers.py`) target Python 3.12 because the VM runs Ubuntu 24.04 (`infra/terraform/variables.tf`).
  - `pika>=1.4.4,<1.5` in `pyproject.toml` avoids Pika 1.5's `BlockingConnection` deprecation while Dramatiq still calls it.
  - Django never purges expired DB sessions; `src/pyracast/retention.py` sweeps them ([Django](https://docs.djangoproject.com/en/6.1/topics/http/sessions/)).
- **PostgreSQL**: Every environment runs the production minor. Minor upgrades need no dump/restore; major upgrades require data migration ([DEPLOYMENT.md](DEPLOYMENT.md#operations-and-recovery), [local-dev-stack.md](flows/local-dev-stack.md); [PostgreSQL](https://www.postgresql.org/support/versioning/)).
- **RabbitMQ**: Default-user env vars apply only on first boot of an empty data volume ([RabbitMQ](https://www.rabbitmq.com/docs/access-control)).
- **Web, files & infra**:
  - Next.js CSP nonces require per-request dynamic rendering (`await connection()` where no request API is read): no static optimization, ISR or CDN caching ([Next.js](https://nextjs.org/docs/app/guides/content-security-policy)).
  - Every XLSX text cell writes string type to block formula injection (`=`, `+`, `-`, `@`, tab, newline; [OWASP](https://owasp.org/www-community/attacks/CSV_Injection)).
  - GitHub-to-GCP workload identity binds numeric `repository_id` and `repository_owner_id`, not re-registrable names ([Google Cloud](https://docs.cloud.google.com/iam/docs/workload-identity-federation-with-deployment-pipelines)).
  - Optional/CI external CLIs: `.NET` SDK (`dotnet`) for `scripts/excel_validator/` (`tests/test_excel_standard.py`), plus `Vale` and `lychee` for `web/content-tools/external-gates.ts`.
  - Sonar documents full Python support up to 3.14 while `sonar-project.properties` tracks the feature release; verify Sonar findings on newer syntax ([Sonar](https://docs.sonarsource.com/sonarqube-cloud/analyzing-source-code/languages/python/)).
