# Local development stack

`scripts/dev.py` runs the product locally; README.md has the commands.

- The launcher accepts only a loopback database and starts it if missing. It uses any reachable broker;
  start RabbitMQ with the Docker command in README.md.
- Local PostgreSQL runs production's release. Data from an older major needs a verified dump and restore
  before the new server can use it; the PostgreSQL helper never deletes a container or volume.
- `pyracast fixture_demo --username USER` needs `PYRACAST_DEBUG=1` and an active staff superuser. It creates
  or resumes a memberless demo workspace with an approved plant and prints the console path for a support
  visit. The plant is an ordinary one: a running dispatcher buys its weather and issues its forecasts
  ([forecast-issuance.md](forecast-issuance.md)).
