# Documentation

Read the page your change touches; each answers one kind of question.

| Need | Page |
| --- | --- |
| Which system-wide rule my change touches: tenancy, sessions, jobs, providers, database, API | [ARCHITECTURE.md](ARCHITECTURE.md) |
| The rules of one product or operations area | [flows/README.md](flows/README.md) |
| What the customer forecast method keeps, from weather to power | [FORECAST_METHOD.md](FORECAST_METHOD.md) |
| What a provider's number means, and what the Solcast reference path claims | [IRRADIANCE.md](IRRADIANCE.md) |
| Which tables, columns and constraints exist (generated) | [DATA_MODEL.md](DATA_MODEL.md) |
| What a solar plant must report, by when, what can be read, and what forecast error costs | [MARKET.md](MARKET.md) |
| What binds a library or service, and where its version is pinned | [STACK.md](STACK.md) |
| What exactly to run on the production host, and what never | [DEPLOYMENT.md](DEPLOYMENT.md) |
| How to work, check and land a change | [AGENTS.md](../AGENTS.md) |
| A forecast for one day looks wrong | [forecast-and-comparison.md](flows/forecast-and-comparison.md) (which issue the day shows), then [forecast-issuance.md](flows/forecast-issuance.md) (which weather it used) |
| An operator alert arrived | [DEPLOYMENT.md](DEPLOYMENT.md#alert-events) |

## Keeping it current
- The code is the source of truth. A page holds only what the code cannot show at a glance: rules with
  their reason, limits set outside the code, hazards and exact operator steps.
- A change that makes a statement here false fixes or deletes it in the same pull request. A new rule goes
  to the page of its area; a new area gets a page and a row in flows/README.md only when no page fits.
- Never add lists of files, symbols, routes, tables or tests, call walks, copied constants, counts, dates,
  versions or history. Name the code location as a path instead. MARKET.md alone carries dates and
  figures, each with its source.
- DATA_MODEL.md is generated: after a model or migration change run the command in its header.
- `tests/test_documentation.py` and `tests/test_version_pins.py` check links, cited paths and names, index
  rows, cited headings, versions and page size.
