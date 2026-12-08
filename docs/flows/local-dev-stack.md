# Local development stack

`scripts/dev.py`, behind `start.cmd`, `stop.cmd` and `status.cmd`, runs the product locally; README.md has the
commands.

- The launcher accepts only a loopback database and starts it if missing. It uses any reachable broker but
  starts a missing one only on Windows at the loopback address; on Ubuntu, start RabbitMQ with the Docker
  command in README.md.
- Local PostgreSQL runs production's release. Data from an older major needs a verified dump and restore
  before the new server can use it; the helpers never delete a data directory, container or volume.
- `pyracast fixture_demo --username USER` needs `PYRACAST_DEBUG=1` and an active staff superuser. It creates
  or resumes a memberless demo workspace with an approved plant and a first synthetic forecast, and prints the
  console path for a support visit.
- The demo plant is an ordinary approved plant: a running dispatcher keeps collecting synthetic forecasts for
  it.
- The synthetic forecast is a reference-path forecast; the customer Forecast screen shows only issued
  forecasts ([forecast-issuance.md](forecast-issuance.md)), so it can stay empty.
