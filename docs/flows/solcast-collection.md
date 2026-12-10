# Solcast collection

Solcast data, collected only for plants with a Solcast site, is a reference path customers never see;
`src/pyracast/connections/` holds accounts and sites and `src/pyracast/forecasts/` collects.

## Accounts and sites
- A provider account is platform-wide and deliberately shared across workspaces: its quota, waits and key
  block affect every plant bound to it.
- The API key is write-only and stored encrypted; one key belongs to one account at most, so two accounts
  never spend one key's allowance.
- Validation spends one request and proves only that the key reaches the site; the site settings rest on the
  operator's recorded confirmation.

## Schedule
- A plant gets at most one forecast job a day at the shared morning reference, with a paired same-day
  estimated-actuals job, and one history job in its local night window (`src/pyracast/collection_window.py`).
- One request per account and day is kept for nightly history; an account whose quota leaves nothing more
  collects history only (`src/pyracast/forecasts/timing.py`).
- Only the latest due slot is scheduled, so an outage collapses to one job; a newer slot makes older waiting
  jobs stale. Restored or imported jobs never move the schedule's start, the job created at approval.
- Jobs due in the morning window wait while the plant's morning forecast job still works, at most until the
  first catch-up check, so the customer forecast gets the worker first. Each dispatcher cycle that holds a
  job moves its due time to that cycle, so it counts as overdue only one lag after its release.
- A stale nightly history job that saved nothing is revived within its window unless a planned refusal ended
  it (`src/pyracast/forecasts/scheduler.py`).

## Requests and retries
- Every request, also from validation and `scripts/check_solcast.py --live`, reserves its ledger row first
  ([ARCHITECTURE.md](../ARCHITECTURE.md#external-providers)); a UTC day's rows count against the account's
  daily quota, and estimated-actuals jobs and validations of approved plants leave room for the day's
  forecasts.
- A job stores at most one snapshot, which later attempts reuse without a request; a published one is
  immutable.
- Claiming a history job moves its next start forward, so a crashed worker cannot cause an earlier request.
- Retries back off with jitter and never sooner than Retry-After (`src/pyracast/provider_retry.py`); waits and
  quota refusals give the attempt back, and refusals or invalid answers fail the job at once.
- A database restore loses the ledger rows written since its dump, so the account can exceed its quota and a
  402 pauses it; run no manual Solcast check that day.

## Waits and key blocks
- A 401 blocks the account's key until it is replaced; a 402 blocks the account until just after the next UTC
  midnight, when Solcast resets allowances; a 429 sets an account-wide wait. A wait is never shortened.
- Replacing the key lifts a 401 block but keeps any wait and the day's count; each approved plant on the
  account is then validated again in the background, within the daily budget, as the replacing operator.
- Only the audited delay reset on the provider account page clears a wait early: use it once Solcast recovers.
