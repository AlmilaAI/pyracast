# Working agreement

Write code, documents and commits in English; explain progress and decisions to the owner in Turkish.

## Start here

- [docs/README.md](docs/README.md) indexes all guides; read only what your change touches.
- Database rules, migrations and review: [docs/DATABASE.md](docs/DATABASE.md).
- Read `docs/IRRADIANCE.md` (provider/reference data), `docs/FORECAST_METHOD.md` (forecasts) and `docs/MARKET.md` + `docs/PLANTS.md` (market hours, plans, money, mails — research and record missing rules first).
- Verification and test rules: `.agents/skills/verify/SKILL.md` and `.agents/skills/writing-tests/SKILL.md`.

## Engineering

- Use CPython 3.15.2 and uv; commit `uv.lock`; never silently downgrade Python or allow prereleases.
- Small cohesive functions, explicit typed boundaries, idiomatic framework features; add abstractions only for concrete needs.
- Keep HTTP, persistence and queues outside calculations. Validate external input; preserve units, missingness and provenance.
- Base alarms, counts and guarantees on state written by their own event and cleared only by resolution — never on retried/requeued/admin fields or timing.
- Keep views thin (access, validation, serialization); put reusable selection and preparation policies in typed application functions.
- Frontend components own one workflow; group co-changing state, use discriminated unions for mutually exclusive async states and derive values.
- CI runs on Ubuntu (production); do not infer OS or live-provider support from mocks or metadata.
- User-facing copy (screen, mail, file, legal page) must help readers decide/act or satisfy law and show our proven strengths; omit what layout/names say, internals, unoffered features and unasked doubts about our work.
- Comment only non-obvious contracts, units, limits or hazards, and our own business decisions: the rule and why, in at most three lines, where someone would change it. No narrative comments, boilerplate docstrings or commented-out code.

## Documentation

- Keep one authoritative explanation per decision and link to it elsewhere.
- Document entry points, behavior, invariants and verification per `docs/README.md`; cut before adding.
- Update or remove invalidated claims in the same PR; prefer checked references to copied values and preserve operational safeguards.

## Workflow

- Find symbols with `rg`; read only needed lines. Before changing shared functions, run `uv run --locked python scripts/agent_graph.py update`, then `query callers_of <fn>` and `query tests_for <fn>` (missing edges do not prove absence). Keep Code Review Graph (`CRG_HOME` via wrapper) and Context7 (`ctx7 library` / `ctx7 docs`) CLI-only — no MCP, install, daemon, watch, embed or wiki commands; verify Context7 leads in primary docs.
- Never read venvs, caches, `htmlcov`, build/data dirs, credentials, secrets or backups (`secrets/`, `.env*` except examples, `.dev/backups/`, Terraform vars/plans/state).
- Make the smallest complete change with a failing-first regression test for bug fixes, testing observable behavior at the boundary. Resolve routine choices from evidence; preserve other writers' changes; escalate only missing authority or consequential choices.
- Work on `pr/*` branches; remove temporary branches locally and remotely after landing. Pushing outside `pr/*`, merging, queuing or dispatching workflows from an agent shell requires `PYRACAST_ORCHESTRATOR_PUSH=1`.
- Commit subjects and PR titles: one plain sentence, <=72 characters including ` (#N)`; add a body only when non-obvious.
- Never mention or credit any AI model, assistant or tool in commits, PRs, code comments or product docs (no `Co-Authored-By` or "Generated with"). Keep customer names, secrets, local MCP config and open security findings out of tracked files.
- Before pushing: run `uv run --locked python scripts/check.py --static-only` and targeted tests (`--no-cov`, or `--changed-coverage -- TEST_PATH ...`). Use a draft PR, mark ready for full CI, land via the [landing rule](docs/flows/developer-quality-gate.md#landing-a-pull-request), and verify Release deployed shipping changes (if unproven, dispatch CI on `main`, then Release).
- Never lower coverage floors or weaken checks. Verify tenant isolation, auth, transactions, concurrency and retries on real PostgreSQL, and numerical invariants independently. Use `uv sync --locked` and `uv build --no-sources`; report checks, skips and limitations concisely.

## Agent allocation

One orchestrator decides, lands and releases. Before coding: close knowledge gaps from primary sources, start from the plant user's decision, and challenge or replace flawed parts of the order.

| Risk | Process |
| --- | --- |
| **Simple** (one right answer) | Build, verify, ship. |
| **Normal** | Close knowledge gaps, plan edge cases, build, test, one review. |
| **Hard** (money, forecast method, mail, migrations, tenancy, sign-in, release, new design) | Research, plan, another family's opinion, decision, build, another family's review, rehearsal, release, production proof. |

Model roles (effort `medium`, `high` or at most `xhigh`; never `max`):
- **Gemini Helium**: mechanical tasks, lookups, log reading.
- **Gemini Neon**: builds simple and normal packages; research, trials, logs, browser work, rehearsals, reviews.
- **GPT Astra 6.3** (`gpt-6.3-astra`, `high`–`xhigh`): plans, builds and reviews demanding and critical packages: algorithms, statistics, forecasts, concurrency, architecture, design.
- **GPT Sol 6.2** (`gpt-6.2-sol`): small checks, normal reviews.
- **Claude Opus 5.6** subagents: critical packages across many parts, reviews of Astra's, final Turkish copy.

Rules: no step the risk does not ask for; workers may choose a better way than ordered; nobody reviews their own change; none reviews a change twice; treat findings as leads while the orchestrator decides on the final diff. Rehearse migrations, mail changes and bulk production data changes on a masked copy with rollback. Keep handoff notes as one short current page. If a model limit is spent, continue with another model.
