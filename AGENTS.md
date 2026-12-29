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
- Before each push run only the static gate and single tests by name. Work in a draft pull request: each push runs the static gate and the changed tests hosted. Mark it ready only when the change is ready for full verification. CI verifies ready pull requests and merge queue groups, never `main` again, and every push that changes a ready pull request's tree starts a full run. When its `CI result` passed, add it to the merge queue by the [landing rule](docs/flows/developer-quality-gate.md#landing-a-pull-request).
- After a change that ships lands, verify that a Release run deployed it or a newer commit that contains it: a landing during a release goes out with the newest commit of `main`. When Release refuses an unproven commit, dispatch CI on `main`, then Release.
- `uv run --locked python scripts/check.py` is the full local gate. For focused checks, use `--static-only`, `--tests-only` or pytest arguments after `--` (add `--no-cov` when selecting tests; the floor applies to the whole suite). Use `--changed-coverage [--base REF] -- TEST_PATH ...` to check changed Python files (default base `origin/main`). See `docs/flows/developer-quality-gate.md` for stages, skips and modes. Never lower the measured coverage floor or weaken checks to obtain green.
- Use `uv sync --locked` for reproducible setup and `uv build --no-sources` for packaging. Shared quality settings live in `pyproject.toml`. Read `.agents/skills/verify/SKILL.md` for verification and `.agents/skills/writing-tests/SKILL.md` when choosing test boundaries; every client uses these same skill files.
- Verify affected tenant boundaries, authorization, transactions, concurrency, retries and numerical invariants. Use real PostgreSQL for database guarantees.
- Report actual checks, skips and limitations concisely. Keep credentials and local MCP configuration out of tracked files.

## Agent allocation

The orchestrator runs in `agy`, where most work stays; call other model families where their strength changes the
result. Before the first line: close knowledge gaps (primary sources, current best practice, ready tools and open
source), start from who at the plant uses the result and which decision it serves, and weigh every point of the
order—replace it with a clearly better way or refuse what makes no sense with its reason.

Match the process to difficulty and risk, not diff size:

- **Simple** (one right answer): do it, check it, ship it.
- **Normal**: short plan with edge cases, build, test, one review by `gpt-6.3-astra`.
- **Hard** (money, forecast method, mail, migrations, tenancy, sign-in, release or a new design): research,
  independent opinions from Opus and `gpt-6.3-astra`, decision, plan, build, review by `gpt-6.3-astra`,
  rehearsal, release and proof in production.

Model roles (choose effort from `medium`, `high` or at most `xhigh`; never use `max` effort on any model):

- **Gemini Helium**: simple and mechanical work, look-ups, reading logs.
- **Gemini Neon**: planning, building, research, browser work.
- **GPT Astra 6.3** (`gpt-6.3-astra`, generally `high`, up to `xhigh` when critical): always consult for
  important decisions, architecture and development design; always assign both normal/medium and
  important/hard reviews, plus algorithms, statistics and concurrency.
- **GPT Sol 6.2** (`gpt-6.2-sol`): reserve only for very simple tasks.
- **Claude Opus 5.6**: hardest decisions, product and design ideas, final Turkish texts.

Nobody reads their own change, and none reads a change twice; a finding is a lead to fix, solve better or refuse with
evidence, and the orchestrator reads the final diff and decides. Rehearse migrations, mail changes and bulk changes of
production data on a masked production copy with a way back. Never credit any AI in commits, pull requests, code
comments or product documents, and keep customer names, secrets and open security findings out of the public
repository. Leave what later sessions need as one short current page. A spent limit or missing model family never
pauses work: continue with another model.
