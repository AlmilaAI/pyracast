# Platform console

## Where

- `src/pyracast/platform_admin/site.py` mounts every view, including `proof_requests.py` under Emails.
- `src/pyracast/accounts/console_proof.py` enforces [proof windows](../ARCHITECTURE.md#authentication-and-sessions).

## How it works

1. Only active staff superusers with a live second factor enter. `PlatformAdminSite` exempts
   only proof and passkey enrolment routes from console proof. There is no sign-in form.
2. Overview (`first_page.py`), plant lists (`src/pyracast/regions/customer_order.py`) and
   Operations read [delivery health](delivery-health-check.md) locally via `health.py`.
3. Operators manage [plant approval](plant-onboarding-and-approval.md), market and weather
   settings, [renewals](retrospective-values.md), trials, sales packs,
   [outreach](email-transport.md) and [offers](company-offers.md).
4. **Private comparisons.** Emails and morning tasks count requests marked *Awaiting reply*.
   Submitted and verified requests stay visible. Waiting requests return when a settled month
   ends after the saved period or the calendar is unknown. Morning mail announces each request
   once and again for each new settled month while waiting. Open previews suggest the
   saved period or latest settled month, whichever ends later.
   Released and expired requests retain their period.
5. Match codes by public directory name. Confirm missing codes and verify authority, including
   for untracked plants, before waiting or copying replies. For public mailboxes, use a
   phone call or another independent check. Replies and drafts follow the request language.
   Review the Turkish comparison before release. Copy the link immediately or open the draft.
   Replacement invalidates the previous link. Sending is manual.

## Must hold

- **Gate parity.** Match `src/pyracast/api/session.py`'s admin flag to prevent redirect loops.
  Proof ages from verification, expires on passkey removal or credential change elsewhere
  and prompts inline on expired submission.
- **Records.** `records.py` shows metadata only, excluding forecast and meter values, accounts,
  addresses, second factors, sessions and `PortfolioFeedToken`. Times use Türkiye time except
  labelled UTC for weather grid, runs and account.
- **Support.** [Visits](support-visit.md) block market collection, plant connection/reconnection,
  weather authority and grid review, market rules, workspace designation, trial roles/adoption,
  outreach and call records across operator sessions.
- **Comparisons.** Public intake (`/proof-request/`, `/tr/proof-request/`) checks no plant or
  account (200/day per IPv6 /48; 2,000/day alerts `proof_intake_full`). Require a passkey
  outside support visits; restrict preview/release to internal plants or requester memberships
  and settled, ready figures. `/app/proof/` strips `#token` from session history, posts once
  to `/api/proofs/view/` for frozen HTML and counts one view. Snapshots survive plant deletion
  (`src/pyracast/outreach/proof_lifecycle.py`, `src/pyracast/retention.py`).
- **Collection.** Stop and Reopen require an operator, a valid reason and the displayed
  version. Stop requires zero active subscriptions and deletes nothing. Rechecks preserve stops
  until a subscriber returns.
- **[Forecast delivery](forecast-email.md#settings).** Stops at midnight, immediately during
  [restore holds](host-supervision-and-alerting.md#backups). Accepted offers covering later days
  block stops. Enabling is immediate. Internal workspaces use spare capacity, bypass ordinary
  alarms, buy no weather on moves and allow [emptying](plant-trash-and-restore.md) approved plants.
- **Sales packs** (`sales_packs.py`) serve HTML/XLSX/JSON with `Cache-Control: private, no-store`
  and return 422 for missing prerequisites.
- **Weather-grid height changes** require permanent pair-specific disposition (actor, time,
  reason). Same-height moves are exempt.
- Only operators can confirm EICs failing solely their check character. Stale forms preserve
  new refusals. Unseen internal plants default to net-export.
- **[Deletion](plant-trash-and-restore.md).** Plants and workspaces go to the bin on one
  confirmation; a final deletion needs the name with its number, who asked and a passkey
  confirmation within the reauthentication window, which the page always asks for anew.
- Workspace, account, incident and point changes write admin history. Plant changes write
  [audit events](audit-trail.md).

## Check

`pyracast inspect_weather_grid_changes --json` lists weather-grid transitions.
See `tests/test_proof_requests.py`, `tests/test_proof_intake.py` and `tests/test_waiting_tasks.py`.
