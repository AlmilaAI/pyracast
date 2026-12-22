# Pyracast

Forecasts of solar plant output by the hour or quarter-hour, compared with metered production, with
outage detection and a daily forecast email: a Django API, a Next.js interface for customers and an
MFA-protected operations console at `/admin/`. PostgreSQL holds all durable state, including jobs
and provider quotas; RabbitMQ wakes the Dramatiq workers.

## Documentation

[docs/README.md](docs/README.md) indexes every guide, [AGENTS.md](AGENTS.md) is the working agreement
for contributors and [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) covers production setup, release and
recovery.

## Set up

On Linux with Docker, install CPython **3.15.2**,
[uv](https://docs.astral.sh/uv/getting-started/installation/) and Node.js **26.13.0+** with npm. From
the repository root:

```text
uv sync --locked
npm --prefix web ci --ignore-scripts
```

Copy `.env.example` to `.env` (ignored); processes read it from their working directory and never
override variables already set. Set `PYRACAST_SECRET_KEY` to a long random value, because nothing
generates it and Django refuses an empty one; with the example's `PYRACAST_DEBUG=1` and console
mail, every other empty entry may stay empty. Plant-specific Solcast accounts and keys belong in
the operations console, not in `.env`.

The launcher below starts a missing local PostgreSQL itself using the pinned Docker image. To start
PostgreSQL by hand, pass the port `.env` names:

```text
uv run --locked python -m scripts.start_postgres --port 5432
```

Run RabbitMQ in Docker:

```text
image=$(python3 deploy/pinned_image.py deploy/rabbitmq/Dockerfile rabbitmq)
docker run -d --name pyracast-rabbitmq --hostname pyracast-rabbitmq -v pyracast-rabbitmq-data:/var/lib/rabbitmq -p 127.0.0.1:5672:5672 "$image"
```

Later, `docker start pyracast-rabbitmq` starts it again.

The PostgreSQL helper is for development only, listens on loopback and trusts every loopback
connection.

## Run locally

```text
uv run --locked python -m scripts.dev start
uv run --locked python -m scripts.dev status
uv run --locked python -m scripts.dev stop
```

`start` compiles the translation catalogs, migrates the database and starts the API, frontend,
collection worker, mailer and dispatcher; open `http://127.0.0.1:3000`. `stop` leaves PostgreSQL
and RabbitMQ running. Launcher rules:
[local development stack](docs/flows/local-dev-stack.md).

### First administrator and demo

```text
uv run --locked pyracast bootstrap_admin --email admin@example.com
uv run --locked pyracast fixture_demo --username USERNAME_SHOWN_BY_BOOTSTRAP
```

`bootstrap_admin` asks for a password and shows a private authenticator QR code, setup key and
link; keep them out of logs. The first sign-in asks for a mailed code: with console mail it is in
`.dev/mailer.log`. `fixture_demo` creates a synthetic plant and its first forecast without RabbitMQ
or provider requests. Open the printed console workspace path to start a support visit. See
[platform administrator access](docs/flows/platform-admin-access.md) and, for the demo,
[local development stack](docs/flows/local-dev-stack.md).

## Verification

```text
uv run --locked python scripts/check.py
```

Options: `uv run --locked python scripts/check.py --help`; stages and landing:
[developer quality gate](docs/flows/developer-quality-gate.md). The web checks need
`web/node_modules`. A direct `pytest` call needs `uv run --locked python scripts/translations.py`
first.

Further checks:

| Command | Checks |
| --- | --- |
| `npm --prefix web exec -- playwright install chromium`, then `npm --prefix web run check` | Web static checks and the mocked-API browser suite |
| `npm --prefix web run build`, then `uv run --locked pytest tests/e2e -m browser -n 1 --no-cov` with PostgreSQL running and the catalogs compiled | Browser scenarios against real Django and PostgreSQL behind the production build |
| `uv run --no-project --python 3.15.2 python scripts/check_scientific.py` | The optional `scientific` extra (needs a C compiler) and the pvlib recomputation of the tracker gain table |
| `npm --prefix web run api:generate` | Regenerates `web/openapi.json` and its types after an API change; commit both |
| `uv build --no-sources` | Packaging |

Live checks reach real services and run only on request; the Solcast capture spends account quota:

| Command or setting | Checks |
| --- | --- |
| `PYRACAST_LIVE_QUEUE=1` with a dedicated `PYRACAST_RABBITMQ_URL`, then `uv run --locked pytest tests/test_live_queue.py tests/test_calibration_runtime.py tests/test_metering_runtime.py tests/test_notifications_runtime.py tests/test_stuck_worker_restart.py --no-cov` | Real-broker delivery tests ([background processing](docs/flows/background-processing.md)) |
| `uv run --locked python scripts/check_solcast.py --live --binding-id BINDING_ID --kind settings` (or `--kind forecast`) | One quota-counted Solcast capture per binding, kind and UTC day ([Solcast collection](docs/flows/solcast-collection.md)) |
| `PYRACAST_EPIAS_LIVE=1`, `EPIAS_LIVE_PLANT_ID` and `EPIAS_LIVE_EIC`, then `uv run --locked pytest tests/test_epias_live.py --no-cov` | Authorized EPİAŞ transparency-service access |

Dependency audit:

```text
uv export --locked --all-groups --all-extras --no-emit-project --no-hashes --output-file audit-requirements.txt
uv run --locked pip-audit --strict --no-deps --disable-pip --requirement audit-requirements.txt
```

Scanning and dependency updates: [dependency and code scanning](docs/flows/dependency-and-code-scanning.md).
