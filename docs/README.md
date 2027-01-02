# Documentation

Read the guide your change touches; each answers one question.

| Need | Page |
| --- | --- |
| System-wide rules: tenancy, sessions, jobs, providers, API | [ARCHITECTURE.md](ARCHITECTURE.md) |
| Database rules: schema, indexes, migrations, roles, retention, recovery | [DATABASE.md](DATABASE.md) |
| Rules of one product or operations area | [flows/README.md](flows/README.md) |
| Customer forecast method, weather to power | [FORECAST_METHOD.md](FORECAST_METHOD.md) |
| Provider irradiance, meter units and limits | [IRRADIANCE.md](IRRADIANCE.md) |
| Excel export writers, invariants and checks | [EXCEL.md](EXCEL.md) |
| Tables, columns and constraints | Models under `src/pyracast/`; live snapshot in `src/pyracast/schema_catalog.json` |
| Market hours, filing, faults and imbalance cost | [MARKET.md](MARKET.md) |
| Plant revenue, roles, onboarding facts and trade words | [PLANTS.md](PLANTS.md) |
| Stack pins and compatibility constraints | [STACK.md](STACK.md) |
| Production setup, operations, alerts and recovery | [DEPLOYMENT.md](DEPLOYMENT.md) |
| Writing and validating Markdoc guides | [content/README.md](../content/README.md) |
| Working agreement, checks and landing | [AGENTS.md](../AGENTS.md) |
| A forecast for one day looks wrong | [forecast-and-comparison.md](flows/forecast-and-comparison.md), then [forecast-issuance.md](flows/forecast-issuance.md) |
| An operator alert arrived | [DEPLOYMENT.md](DEPLOYMENT.md#alert-events) |

## Keeping it current

Each guide answers one question and stays short enough to read before opening the implementation.

- Name the few entry points a change starts from and their responsibilities.
- Explain decisions, observable behavior, external limits and non-obvious invariants.
- Keep exact operator commands, safety conditions and recovery steps.
- Link to the single authority for shared rules and changing values.
- Remove history, file/symbol inventories, call walks, copied constants and duplicate explanations. `MARKET.md` and `PLANTS.md` alone carry sourced dates and figures.
- Update or remove invalidated statements in the same pull request; add a new area page and row in [flows/README.md](flows/README.md) only when no page fits.

Area guides use `Where`, `How it works`, `Must hold` and, when useful, `Check`. `tests/test_documentation.py` and `tests/test_version_pins.py` enforce links, cited paths and symbols, index rows, headings, versions and word ceilings.
