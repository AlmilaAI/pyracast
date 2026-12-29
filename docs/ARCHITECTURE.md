# Architecture

The system-wide rules a change must keep; each area's own rules are under [flows/](flows/README.md).

## What the system does

Companies register solar plants and a platform administrator approves them. Jobs buy weather data, forecast each plant's output by the hour or quarter-hour, compare it with
metered production, detect outages and mail a daily forecast. Customers read saved results in the Next.js app
under `web/`; operators use the Django console. Customers see only the method of
[FORECAST_METHOD.md](FORECAST_METHOD.md).

## Names

New code uses these names only; stored names stay. Trade words:
[PLANTS.md](PLANTS.md#words).

| On screen | In code |
| --- | --- |
| santral (plant) | `Plant`, on a `Region` that holds place and approval |
| çalışma alanı (workspace) | `Tenant` |
| kesinti (outage) | `PlantIncident` |
| olası kesinti (possible outage) | `OutageCandidate` |
| gerçekleşen üretim (actual production) | `EpiasSnapshot` from the meter, `ProductionObservation` from a file or edit |
| tahmin (forecast) | `MethodIssue` for one day, recalculated as `MethodIssueVersion` |
| tahmin e-postası (forecast email) | `ReminderSchedule`; each sending a `NotificationDelivery` |
| KGÜP (production plan) | `OfficialScheduleSnapshot`, read from EPİAŞ |

## Processes and modules

- PostgreSQL holds all durable state. A RabbitMQ message holds nothing its row lacks, so any process
  can restart without losing work. Mail has its own worker, so provider work never delays a sign-in code.
- Settings and shared credentials come from environment variables; the ignored `.env` never overrides a set
  one.
- Logs except the security log go to stderr; stdout belongs to command output.
- API views, console views, commands and job actors call the same operations, so a rule is enforced once.
  Views check access, validate and serialize; serializers do not write; no model signal holds business logic.
- Packages form layers, and a new upward import fails `tests/test_import_contract.py`. The lowest layer,
  the calculations among it, imports no framework and keeps units and missing values.

## Tenancy and authorization

- Access comes from an active membership of the workspace the URL names; workspace ownership is never a
  writable request field. The database allows one administrator per workspace and no platform account member.
  Staff use workspace routes only in a [support visit](flows/support-visit.md).
- Access is checked three times: the route table in `src/pyracast/api/permissions.py` refuses an unlisted
  route or method, querysets scope reads to the URL's workspace, and each operation checks the role again.
- A writer locks the workspace row and rereads the membership under it, so a removal or administrator change
  cannot interleave; reads take no workspace lock.
- Lock order (`tests/test_lock_order.py`): account row, then workspace, location, plant and the row under
  change.
- A weather purchase locks feed, point spend and repair allowance, then weather service, settings, archive
  floors and accounting rows, then item, attempt and grid series. A morning purchase locks its opportunities
  by ascending ID in place of the first group, never in one transaction with that group or a workspace,
  location, plant or slot-job lock. Floor changes lock affected points in coordinate order. Claims update
  service cursors last, lane before workspace.
- Meter matching, after the account-to-plant rows, share-locks both `DirectoryHead` rows, realtime first.
  Publication locks `MarketAccount`, one head, then `DirectoryRefresh`, without private locks; claim and
  refusal skip the head.

## Authentication and sessions

- django-allauth's headless browser API is the only sign-in path; social sign-in never matches accounts by
  email. One origin serves pages, `/api/` and `/admin/`, so the session cookie stays `HttpOnly` and host-only.
- Revocable, tenant-scoped read-only portfolio feed tokens (`PortfolioFeedToken`) authenticate only
  `/api/feeds/<tenant_id>/portfolio.{csv,xlsx}` via HTTP Basic or Bearer headers (never query strings);
  only SHA-256 digests are stored, and feed tokens never act as user sessions or reach any other route.
- The browser reads the CSRF token from the session endpoint, again after each sign-in, which rotates it. DRF
  checks CSRF only for signed-in callers: a view that anonymous callers can change adds `csrf_protect`.
- The console needs a recent proof by authenticator app or passkey, the sign-in included, to read and to write
  ([gate](flows/platform-console.md)). A change to the sign-in itself needs a separate, newer confirmation
  (windows in `src/pyracast/settings.py`).
- Requests of one session run one at a time, slow reads excepted (`finish_with_session`), under a PostgreSQL
  advisory lock, which needs a direct connection per request: connection pooling is refused.
- Sign-in rate limits live in a PostgreSQL cache on an autocommit connection, so a rollback cannot reset
  them; API throttles count per process in memory and are no security control.
- Stored secrets are encrypted under keys derived from the application key (`src/pyracast/encryption.py`):
  this guards a database-only leak, not the host ([rotation](DEPLOYMENT.md#key-rotation)).

## Background work

- The dispatcher writes a job row before it publishes, so a failed publish leaves it for the next cycle.
- PostgreSQL owns retries: actors never retry and a job runs only under its lease. Delivery is at least once,
  so every job must be safe to run twice; after an outside call it rechecks its lease under lock.
- Mail goes out at most once: a send interrupted after its transmit marker ends uncertain, never retried.
- Timeouts, leases and time limits live in `src/pyracast/background/deadlines.py`; their relation is the
  [clock ladder](flows/background-processing.md#clock-ladder).
- Logs never carry a password, code, token, secret, address, name or exception text (API tracebacks aside).

## Shared meter collection

A public period has one feed identity and no workspace owner; its checks, transmission history and
incidents survive plant removal. Private subscriptions bind eligible plants to it, and only the
projection writes plant readings. Public transactions commit before private fanout so plant locks cannot
stall shared purchases ([meter collection](flows/epias-collection.md)).

## External providers

- No transaction stays open across a provider or mail call, so no row lock waits on the network.
- Provider calls use the limits of `src/pyracast/outbound.py`, follow no redirect and make one attempt; a
  retry is a later job attempt.
- Every weather exchange reserves capacity first; the HTTP adapter carries exchange shape and reported cost,
  while [weather accounting](flows/hosted-weather.md) owns durable receipts, shared operational reserve and
  refusal evidence.
- The free files of the [weather centres](flows/weather-centres.md) are the exception: they reserve nothing,
  have no job row and ask a busy store again within their time.
- A runtime secret key needs a prefix `deploy/host_contract.py` allows; the host silently drops other keys.
- A new data source's names join the leak guard in `tests/test_customer_confidentiality.py`.

## Database

- Django migrations alone own the schema. Their history starts at one `0001_initial` per app and is
  forward-only from there: a fix is a new migration, and an applied one never changes.
- A migration that must refuse stored rows opens with `pyracast.db.Precondition`, enforced when it runs.
  `migrate --plan` checks it early only where every parent migration has already run, and cannot see rows
  written after planning.
- The database enforces what must never break; objects a model cannot declare are listed in
  `src/pyracast/schema_objects.py`, and the migration that creates or changes one holds its SQL in full.
  This is no row-level security: direct SQL never creates business records.
- Acquisitions are immutable snapshots and corrections append revisions; a published forecast keeps the
  configuration and outage knowledge it was issued with. Triggers refuse changes.
- Times are UTC with the location's IANA zone; units are in the names; unknown values stay null, never zero.
  Read live rows through the `active()` managers: a trashed location hides everything under it.
- Four intervals stay independent: each stored measurement carries its own (15, 30 or 60 minutes), forecast
  delivery follows the plant's (15 or 60), the forecast method calculates hourly, and market periods follow the
  published contract.
- A model change regenerates the catalog (`scripts/write_schema_catalog.py`) and API types; a new reference to a
  purged row needs a step in `src/pyracast/trash.py`.
- On large tables, build each concurrent index in its own non-atomic migration and expand, backfill, switch,
  then contract; recovery is forward repair ([DEPLOYMENT.md](DEPLOYMENT.md#operations-and-recovery)).
- Read slowness from three places: application `slow_statement` lines (≥1 s without values, `backend`, and
  plan outline from 5 s), `postgres` `still waiting for` lines (lock-holding `backend`), and
  `pg_stat_statements` (time and temp files; the application role reads its own SQL). Server error,
  lock-wait and temp-file logs omit SQL text (which holds values), though broken constraints or deadlocks
  can still name values.

## API contract

- The customer API serves only what the web app calls; state changes are operations, never status fields.
- Every `/api/` failure has one body whose code comes from the closed `pyracast.errors.ErrorCode`. Raise
  `pyracast.errors.DomainError` or its kinds; `tests/test_error_raise_sites.py` refuses other error answers.
- Messages never carry stack or database text. A server error names its logged traceback by request id; a
  lock wait, deadlock or statement timeout answers with its own retryable code.
- Customer bodies never name a provider, weather model or method: serializers allowlist fields and
  nothing filters the answer afterwards. Allauth answers, middleware refusals, the console, health checks and
  mail must never carry provider detail either.
