# Platform console

## Where

- `src/pyracast/platform_admin/site.py` mounts all views (`proof_requests.py` under Emails;
  `tenants.py`, `member_page.py` for workspaces/people).
- `src/pyracast/accounts/console_proof.py` enforces [proof windows](../ARCHITECTURE.md#authentication-and-sessions).

## How it works

1. Only active staff superusers with a live second factor enter; `PlatformAdminSite` exempts
   only proof/passkey-enrolment routes (no sign-in form).
2. Overview (`first_page.py`), plant lists (`src/pyracast/regions/customer_order.py`) and
   Operations read [delivery health](delivery-health-check.md) locally via `health.py`.
3. Operators manage [plant approval](plant-onboarding-and-approval.md), market/weather settings,
   [past days](retrospective-values.md), trials, sales packs, [outreach](email-transport.md)
   and [offers](company-offers.md).
4. **Private comparisons.** Emails and morning tasks count *Awaiting reply*; submitted and
   verified stay visible. Waiting requests return once a settled month passes the saved period
   (or unknown calendar); morning mail announces each once and per new settled month. Open
   previews suggest the later of saved period or latest settled month; released/expired retain
   theirs.
5. Match missing codes by public directory plant name; confirm missing codes and authority
   (including untracked plants) before waiting or replying; independently check public
   mailboxes. Replies and opened drafts follow request language. Review Turkish comparisons
   before release, copy links or open drafts immediately; replacement invalidates prior links;
   sending is manual.

## Must hold

- **Gate parity.** Match `src/pyracast/api/session.py`'s admin flag to prevent redirect loops.
  Proof ages from verification, expires on passkey removal or credential change elsewhere
  and prompts inline on expired submission.
- **Records.** `records.py` shows metadata only, excluding forecast and meter values, accounts,
  addresses, second factors, sessions and `PortfolioFeedToken`. Times use Türkiye time except
  labelled UTC for weather grid, runs and account.
- **People & activity.** *Last use* takes the newest of `UserActivity` (hourly per active
  account, erased with it), sessions and `last_login`, excluding our accounts and support
  visits on the workspaces list; person pages omit empty facts, IPs and user agents.
- **Support.** [Visits](support-visit.md) block market collection, plant connection/reconnection,
  weather authority, grid review, market rules, first past day, workspace designation, trial
  roles/adoption, outreach and call records across operator sessions.
- **Comparisons.** Public intake (`/proof-request/`, `/tr/proof-request/`) checks no plant or
  account (200/day per IPv6 /48; 2,000/day alerts `proof_intake_full`). Require a passkey
  outside support visits; restrict preview/release to internal plants or requester memberships
  and settled, ready figures. `/app/proof/` strips `#token` from session history, posts once
  to `/api/proofs/view/` for frozen HTML and counts one view. Snapshots survive plant deletion
  (`src/pyracast/outreach/proof_lifecycle.py`, `src/pyracast/retention.py`).
- **Collection.** Stop and Reopen require an operator, a reason and the displayed version.
  Stop requires zero active subscriptions and deletes nothing; rechecks preserve stops until
  a subscriber returns.
- **[Forecast delivery](forecast-email.md#settings).** Stops at midnight, immediately during
  [restore holds](host-supervision-and-alerting.md#backups); accepted future offers block
  stops. Enabling is immediate. Internal workspaces use spare capacity, bypass ordinary
  alarms, buy no weather on moves and allow [emptying](plant-trash-and-restore.md) approved plants.
- **Sales packs** (`sales_packs.py`) serve HTML/XLSX/JSON with `Cache-Control: private, no-store`
  and return 422 on missing prerequisites.
- **Weather-grid height changes** require permanent pair-specific disposition (actor, time,
  reason); same-height moves are exempt.
- Only operators confirm EICs failing solely their check character; stale forms preserve
  refusals, and unseen internal plants default to net-export.
- Workspace, account, incident and point changes write admin history; plant changes write
  [audit events](audit-trail.md).

## Check

`pyracast inspect_weather_grid_changes --json` lists weather-grid transitions.
See `tests/test_proof_requests.py`, `tests/test_proof_intake.py` and `tests/test_waiting_tasks.py`.
