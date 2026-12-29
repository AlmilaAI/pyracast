# Architecture

System-wide rules every change must keep; area rules live under [flows/](flows/README.md). Customers see only [FORECAST_METHOD.md](FORECAST_METHOD.md).

## Entry points

| Concern | Where |
| --- | --- |
| Config & logging | `src/pyracast/settings.py`, `src/pyracast/log_lines.py`, `src/pyracast/log_redact.py` |
| Route access & API errors | `src/pyracast/api/permissions.py`, `src/pyracast/api/errors.py` |
| Portfolio feed tokens | `src/pyracast/accounts/feed_tokens.py` |
| Job deadlines & retries | `src/pyracast/background/deadlines.py`, `src/pyracast/background/retry_policy.py` |
| Outbound HTTP limits | `src/pyracast/outbound.py` |
| DB triggers & purge | `src/pyracast/schema_objects.py`, `src/pyracast/trash.py` |

## Names

New code uses these names; stored names stay. Trade words: [PLANTS.md](PLANTS.md#words).

| On screen | In code |
| --- | --- |
| santral (plant) | `Plant` on a `Region` (location + approval) |
| çalışma alanı (workspace) | `Tenant` |
| kesinti / olası kesinti | `PlantIncident` / `OutageCandidate` |
| gerçekleşen üretim | `EpiasSnapshot` (meter), `ProductionObservation` (file/edit) |
| tahmin (forecast) | `MethodIssue` (day), recalculated as `MethodIssueVersion` |
| tahmin e-postası | `ReminderSchedule`; each send is `NotificationDelivery` |
| KGÜP (production plan) | `OfficialScheduleSnapshot` (EPİAŞ) |

## Processes and modules

- PostgreSQL holds all durable state; RabbitMQ messages add nothing their row lacks, so restarts lose no work. Mail runs on its own worker so provider work never delays sign-in codes.
- Config and shared secrets come from env vars; `.env` never overrides exported vars.
- Application logs emit bounded single-line `structlog` JSON (`<= 4090` bytes, `StructuredLineFormatter`; `PYRACAST_LOG_FORMAT=console` only when `DEBUG=1`) to `stderr`. `gunicorn.access` writes to `stdout`; `pyracast.security` writes to `stdout` or `PYRACAST_SECURITY_LOG_PATH`.
- API/console views, commands and job actors share one operation layer. Views check access, validate and serialize; serializers never write; signals hold no business logic.
- Strict package layers (`tests/test_import_contract.py`); calculations import no framework and keep units/missingness.

## Tenancy and authorization

- Access requires an active membership in the URL's workspace; ownership is never writable. DB enforces one admin per workspace and forbids platform accounts as members. Staff enter workspaces only via [support visit](flows/support-visit.md).
- Triple access check: `src/pyracast/api/permissions.py` denies unlisted routes/methods, querysets scope reads to URL workspace, operations recheck roles. Writers lock the workspace row and reread membership; reads take no workspace lock.
- Lock hierarchy (`tests/test_lock_order.py`):
  - Entities: account -> workspace -> location -> plant -> target row.
  - Weather purchases: feed/point-spend/repair-allowance -> weather service/settings/archive-floors/accounting -> item/attempt/grid-series. Morning purchases lock opportunities by ascending ID instead of group 1 (never mixed with group 1 or entity/slot-job locks). Floor updates lock points in coordinate order; claims update service cursors last (lane before workspace).
  - Meter matching: account-to-plant rows -> share-lock both `DirectoryHead` rows (realtime first). Publication locks `MarketAccount`, one head, then `DirectoryRefresh` without private locks; claim/refusal skip the head.

## Authentication and sessions

- `django-allauth` headless browser API is the sole sign-in path; social login never matches by email. One origin serves pages, `/api/` and `/admin/`, keeping session cookies `HttpOnly` and host-only.
- Revocable tenant-scoped `PortfolioFeedToken`s authenticate only `/api/feeds/<tenant_id>/portfolio.{csv,xlsx}` via Basic/Bearer headers (never query strings), require active `WorkspaceRole.ADMIN` membership, store SHA-256 digests only and never act as sessions or reach other routes.
- Browsers fetch CSRF from the session endpoint (and after sign-in rotates it). DRF checks CSRF for signed-in callers only; anonymous mutating views add `csrf_protect`.
- Console requires recent authenticator/passkey proof to read/write ([gate](flows/platform-console.md)); sign-in changes need fresher confirmation (`src/pyracast/settings.py`).
- Same-session requests serialize under a PostgreSQL advisory lock (slow reads release early via `finish_with_session`), requiring direct connections — pooling is refused.
- Sign-in rate limits and portfolio feed auth-failure/read limits live in the PostgreSQL autocommit `AuthenticationCache`, fail-closed against rollbacks; in-memory DRF throttles are not security controls.
- Stored secrets encrypt under keys derived from the application key (`src/pyracast/encryption.py`), guarding DB-only leaks ([rotation](DEPLOYMENT.md#key-rotation)).

## Background work

- Dispatcher writes the job row before publishing; failed publishes retry next cycle.
- PostgreSQL owns retries: actors never retry and run only under their lease. Delivery is at least once (idempotent jobs recheck lease under lock after external calls).
- Mail sends at most once: interruption after the transmit marker ends uncertain and never retries.
- Timeouts/leases live in `src/pyracast/background/deadlines.py` ([clock ladder](flows/background-processing.md#clock-ladder)).
- Logs never carry passwords, codes, tokens, secrets, addresses, names, raw tracebacks or exception text; every app/API exception logs only redacted structural metadata (`error_type`, `origin`, `cause_types`, `sqlstate`, `constraint_name`, bounded `frames` of `module:lineno:func`).

## Shared meter collection

Public periods share one feed identity without a workspace owner; checks, transmissions and incidents survive plant removal. Private subscriptions bind eligible plants and only projection writes readings. Public transactions commit before private fanout so plant locks cannot stall shared purchases ([meter collection](flows/epias-collection.md)).

## External providers

- Never hold a DB transaction open across provider or mail I/O.
- Provider calls use `src/pyracast/outbound.py` limits, disable redirects and make one attempt; retries are new job attempts.
- Hosted weather reserves capacity first ([weather accounting](flows/hosted-weather.md) owns receipts, reserve and refusals). Free [weather centres](flows/weather-centres.md) reserve nothing, have no job row and retry busy stores within their window.
- Runtime secret keys need prefixes allowed by `deploy/host_contract.py`; others are dropped silently. New source names join `tests/test_customer_confidentiality.py`.

## Database

- Forward-only Django migrations own the schema (`0001_initial` per app); applied migrations never change. Migrations refusing existing rows open with `pyracast.db.Precondition` (`migrate --plan` limits: [release pipeline](flows/release-pipeline.md)).
- Non-model constraints/triggers live in `src/pyracast/schema_objects.py` with full SQL in migrations. Direct SQL never creates business records.
- Acquisitions are immutable snapshots; corrections append revisions; triggers freeze published forecast configuration and outage state.
- UTC timestamps + location IANA zone; units in names; unknowns stay null. Read live rows via `active()` managers so trashed locations hide descendants.
- Independent intervals: measurements (15/30/60 min), delivery (plant 15/60), forecast method (hourly), market periods (contract).
- Model changes regenerate `src/pyracast/schema_catalog.json` (`scripts/write_schema_catalog.py`) and API types; new purged-row references need a step in `src/pyracast/trash.py`. Build concurrent indexes in separate non-atomic migrations (expand -> backfill -> switch -> contract; forward repair per [DEPLOYMENT.md](DEPLOYMENT.md#operations-and-recovery)).
- Slowness diagnostics: `slow_statement` logs (>=1 s without values, `backend`, plan from 5 s), PostgreSQL `still waiting for` lock-wait logs and `pg_stat_statements`. Server error, lock-wait and temp-file logs omit SQL text (constraint/deadlock details can still name values).

## API contract

- Customer API serves `web/` and portfolio feed clients (Excel/Power Query); mutations are operations, never status fields.
- Every `/api/` failure returns one envelope keyed by `pyracast.errors.ErrorCode`. Application code raises `pyracast.errors.DomainError` (`tests/test_error_raise_sites.py`); framework and unhandled errors map to the same envelope in `src/pyracast/api/errors.py`.
- Messages expose no stack/DB text. Server errors cite their logged structured error record (`api_server_error` by `request_id`); lock waits, deadlocks and statement timeouts return retryable codes.
- Customer/allauth/middleware/console/health/mail outputs never name a provider, weather model or method (allowlisted serializers).
