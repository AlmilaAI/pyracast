# Local development stack

Running Pyracast locally with PostgreSQL, RabbitMQ and optional seeded demo data. Commands
live in [README.md](../../README.md).

## Where

- `scripts/dev.py`, `scripts/dev_dependencies.py` — local launcher and dependency checks.
- `scripts/start_postgres.py` — local PostgreSQL container helper matching production's
  release.
- `src/pyracast/plants/management/commands/fixture_demo.py` — demo workspace/plant seeder.

## How it works

1. `scripts/dev.py` accepts only a loopback PostgreSQL database (starting it via
   `scripts/start_postgres.py` if absent) and connects to any reachable RabbitMQ broker.
2. `pyracast fixture_demo --username USER` creates or resumes a memberless demo workspace with
   an approved plant and prints the console path for a support visit.

## Must hold

- **Safe PostgreSQL upgrades:** `scripts/start_postgres.py` never deletes a container or
  volume; upgrading across PostgreSQL majors requires a verified dump and restore.
- **Demo prerequisites and live behaviour:** `fixture_demo` requires `PYRACAST_DEBUG=1` and an
  active staff superuser. The seeded plant is an ordinary external plant, so a running
  dispatcher buys its weather and issues its forecasts
  ([forecast-issuance.md](forecast-issuance.md)).
