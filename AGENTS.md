# Working agreement

Pyracast forecasts solar plant output by the hour or quarter-hour, compares it with metered production, detects outages and mails a daily forecast.
Start at `docs/README.md`: it indexes the stack reference and the area guides. Read `docs/IRRADIANCE.md` when changing provider data or reference-path calculations, and `docs/FORECAST_METHOD.md` when changing the forecast method.
Before work that touches market hours, plans, money or mails, read `docs/MARKET.md` for the rule and `docs/PLANTS.md` for the people; a rule neither names is researched first and added there.
Write code, documents and commits in English; explain progress and decisions to the owner in Turkish.

## Engineering

- Use CPython 3.15.2 and uv. Lock stable compatible dependencies; commit the lockfile. Verify upgrades deliberately; never silently downgrade Python or use prereleases.
- Prefer small cohesive functions, explicit boundaries, type hints and idiomatic framework features. Add abstractions only for actual needs.
- Keep HTTP, persistence and queue details outside calculations. Validate external input; preserve units, missingness and provenance.
- Base an alarm, a count or a guarantee on state that its own event writes and only its resolution clears, not on a field that retries, requeues or administrator actions also rewrite, and not on timing.
- Keep views focused on access, input validation and serialization; place reusable selection and preparation policies in application functions. Use typed values at boundaries and avoid generic service or repository layers without a concrete need.
- Give frontend components one workflow to own. Group state that changes together, use discriminated unions for mutually exclusive async states and derive values instead of keeping duplicate state.
- CI runs on Ubuntu, the production system. Use focused local checks for fast feedback and run long or resource-intensive verification in CI. Do not infer OS or live-provider support from mocks or metadata.
- Every text a person reads (screen, mail, file, legal page) helps that reader decide or act, or the law demands it. Leave out what the layout or a clear name already says, how things work inside and what is not offered; in doubt, leave it out.
- Keep comments only for non-obvious contracts, units, external limits or hazards. No narrative comments, boilerplate docstrings or commented-out code.
- Keep one short source of truth per decision; update existing documents instead of creating routine reports or speculative plans.
- A change that makes a statement in a document false fixes or deletes it in the same pull request; `docs/README.md` says what belongs in a document.

## Workflow

- Find symbols with `rg` and use the shared code graph for callers and related tests. Read only the lines needed for the task. IDE navigation is optional when requested and available.
- Do not read virtual environments, caches, htmlcov, build output or data directories as source context, and never read credentials, secrets or backups (`secrets/`, `.env*` except examples, `.dev/backups/`, Terraform variables, plans and state). The direct-read hook refuses both for file and IDE reads; it is an accident guard, not a boundary: shell and search stay open.
- For unknown or version-sensitive APIs, run `ctx7 library <name> <question>`, then `ctx7 docs <id> <question>`. Treat results as leads and verify important claims in current primary documentation. If Context7 is unavailable or its quota is exhausted, report the limitation and continue with official documentation.
- Before changing a function used elsewhere, refresh with `uv run --locked python scripts/agent_graph.py update`, then run `uv run --locked python scripts/agent_graph.py query callers_of <fn>` and `uv run --locked python scripts/agent_graph.py query tests_for <fn>`. Missing edges do not prove absence of callers.
- Use the shared graph wrapper in every client; it keeps graph data in a per-user cache outside the repo, passes the same `CRG_HOME` to updates and queries, and honors an external absolute `CRG_HOME` override. Read the underlying CLI's `--help` when flags are unclear.
- Context7 and Code Review Graph are CLI-only: no Context7 MCP/setup; no graph MCP/install/daemon/watch/embed/wiki commands.
- Make the smallest complete change. Bug fixes include a regression test that fails before the fix. Test observable behavior at the relevant boundary.
- Complete authorized work autonomously; resolve routine choices from evidence. Preserve other writers' changes and escalate only missing authority or consequential unresolved choices.
- Commit verified work on a `pr/*` branch. Land temporary branches before removing them locally and remotely. Keep only `main` after integration. From an agent shell, a push to anything but a `pr/*` branch, a pull request merge, or adding it to the merge queue, or a workflow dispatch needs `PYRACAST_ORCHESTRATOR_PUSH=1`; the shell hook refuses it otherwise.
- Write each commit subject and pull request title as one plain sentence that says what changes, at most 72 characters including the ` (#N)` the squash adds; add a body only when the reason is not obvious. Never mention an AI model, assistant or tool in a commit message, a pull request, a code comment or a document: no `Co-Authored-By` line for a model and no "Generated with" line.
- Before each push run only the static gate and single tests by name. Work in a draft pull request: each push runs the static gate and the changed tests hosted. Mark it ready only when the change is ready for full verification. CI verifies ready pull requests, merge queue groups and `main`, and every push that changes a ready pull request's tree starts a full run. When its `CI result` passed, add it to the merge queue by the [landing rule](docs/flows/developer-quality-gate.md#landing-a-pull-request).
- After a change that ships lands, verify `main` CI and the deployment of the commit that contains the landed one: a commit landed inside a group, or whose waiting `main` run a newer landing replaced, is deployed by the newer commit's release. Check existing runs before using the manual CI dispatch to recover a missing automatic run.
- `uv run --locked python scripts/check.py` is the full local gate. For focused checks, use `--static-only`, `--tests-only` or pytest arguments after `--` (add `--no-cov` when selecting tests; the floor applies to the whole suite). Use `--changed-coverage [--base REF] -- TEST_PATH ...` to check changed Python files (default base `origin/main`). See `docs/flows/developer-quality-gate.md` for stages, skips and modes. Never lower the measured coverage floor or weaken checks to obtain green.
- Use `uv sync --locked` for reproducible setup and `uv build --no-sources` for packaging. Shared quality settings live in `pyproject.toml`. Read `.agents/skills/verify/SKILL.md` for verification and `.agents/skills/writing-tests/SKILL.md` when choosing test boundaries; every client uses these same skill files.
- Verify affected tenant boundaries, authorization, transactions, concurrency, retries and numerical invariants. Use real PostgreSQL for database guarantees.
- Report actual checks, skips and limitations concisely. Keep credentials and local MCP configuration out of tracked files.

## Agent allocation

Size the work by risk, not by the size of the diff. Before the first line: close the gaps in knowledge (primary
documentation, how the best do it, open source), ask whether a ready tool does it, weigh each point of the order, then
plan; a better way replaces the order, a bad point is refused with its reason. Every step runs on the simplest model
and effort that give the same answer: Gemini Helium, GPT Sol, Claude Sonnet or Haiku for simple work with one right
answer; Gemini Neon at `high` for writing from a short order. Codex Astra reads, with narrow questions, only what
touches money, email, migrations, tenancy, sign-in, concurrency, the release pipeline, the forecast method or a
statement of law; a fresh Gemini Neon that did not write the change reads screens, data access and texts; a simple
change needs no reader. The coordinator reads the diff last and decides. Where a design is open, ask Astra first.
Claude Opus writes where two rounds have failed or a wrong step cannot be undone. A migration or a mail change is
rehearsed on a production copy. Nobody reads their own change and none reads a change twice. A finding is a lead: fix
it, solve it a better way or refuse it with evidence. Start from who at the plant uses the result and which decision
it serves; judge every roadmap item before building it. Leave what later sessions need as one short current page. A
spent limit or a missing family never pauses work. Never the `max` effort.
