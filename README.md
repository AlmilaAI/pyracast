# Pyracast

Solar plant output forecasting (hourly/quarter-hourly), metered production comparison, outage detection and daily forecast email: Django API, Next.js customer UI and MFA-protected console at `/admin/`. PostgreSQL holds all durable state; RabbitMQ wakes Dramatiq workers.

## Repo map

- `src/pyracast/` — Django API, calculations, provider adapters and Dramatiq workers.
- `web/` — Next.js app and Markdoc tooling (`web/content-tools/`).
- `deploy/`, `infra/terraform/` — production Compose host, scripts and GCP Terraform.
- [docs/README.md](docs/README.md) — guide index; [AGENTS.md](AGENTS.md) — working agreement; [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) — production runbook.

## Setup

On Linux with Docker, install CPython **3.15.2**, [uv](https://docs.astral.sh/uv/getting-started/installation/) and Node.js **26.13.0+** with npm:

```text
uv sync --locked
npm --prefix web ci --ignore-scripts
```

Copy `.env.example` to `.env` (git-ignored; never overrides exported variables) and set `PYRACAST_SECRET_KEY` to a long random value. With `PYRACAST_DEBUG=1` and console mail, other empty entries may stay empty.

The dev launcher starts a dev-only loopback PostgreSQL container automatically (trusts all loopback connections; manual: `uv run --locked python -m scripts.start_postgres --port 5432`). Start RabbitMQ once:

```text
image=$(python3 deploy/pinned_image.py deploy/rabbitmq/Dockerfile rabbitmq)
docker run -d --name pyracast-rabbitmq --hostname pyracast-rabbitmq -v pyracast-rabbitmq-data:/var/lib/rabbitmq -p 127.0.0.1:5672:5672 "$image"
```

Later, reuse it with `docker start pyracast-rabbitmq`.

## Run locally

```text
uv run --locked python -m scripts.dev start
uv run --locked python -m scripts.dev status
uv run --locked python -m scripts.dev stop
```

`start` compiles translations, migrates PostgreSQL and runs API, frontend, worker, mailer and dispatcher at `http://127.0.0.1:3000` ([local development stack](docs/flows/local-dev-stack.md)). `stop` leaves PostgreSQL and RabbitMQ running.

Create the first administrator and a demo plant ([platform administrator access](docs/flows/platform-admin-access.md)):

```text
uv run --locked pyracast bootstrap_admin --email admin@example.com
uv run --locked pyracast fixture_demo --username USERNAME_SHOWN_BY_BOOTSTRAP
```

Keep the authenticator QR code, setup key and link out of logs; the first sign-in code is written to `.dev/mailer.log`.

## Verify

```text
uv run --locked python scripts/check.py
```

Stages and options: `scripts/check.py --help` and [developer quality gate](docs/flows/developer-quality-gate.md). Direct `pytest` needs compiled catalogs (`uv run --locked python scripts/translations.py`).

| Command | Checks |
| --- | --- |
| `npm --prefix web exec -- playwright install chromium`, then `npm --prefix web run check` | Web static checks and mocked-API browser suite |
| `npm --prefix web run build`, then `uv run --locked pytest tests/e2e -m browser -n 1 --no-cov` | Full-stack browser scenarios (needs PostgreSQL + catalogs) |
| `uv run --no-project --python 3.15.2 python scripts/check_scientific.py` | Optional `scientific` extra (C compiler) + pvlib reference check |
| `npm --prefix web run api:generate` | Regenerates `web/openapi.json` and TS types (commit both) |
| `uv build --no-sources` | Packaging |
| `PYRACAST_LIVE_QUEUE=1` + dedicated `PYRACAST_RABBITMQ_URL`, then `uv run --locked pytest tests/test_metering_runtime.py tests/test_notifications_runtime.py tests/test_stuck_worker_restart.py tests/test_broker_idle.py --no-cov` | Live-broker delivery (run only on request; [background processing](docs/flows/background-processing.md)) |
| `PYRACAST_EPIAS_LIVE=1`, `EPIAS_LIVE_PLANT_ID`, `EPIAS_LIVE_EIC`, then `uv run --locked pytest tests/test_epias_live.py --no-cov` | Authorized live EPİAŞ check (run only on request) |

Dependency audit ([dependency and code scanning](docs/flows/dependency-and-code-scanning.md)):

```text
uv export --locked --all-groups --all-extras --no-emit-project --no-hashes --output-file audit-requirements.txt
uv run --locked pip-audit --strict --no-deps --disable-pip --requirement audit-requirements.txt
uv run --no-config --locked --no-build --script scripts/npm_audit.py web
```
