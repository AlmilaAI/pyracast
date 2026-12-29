# Platform console

The Django console under `/admin/` lets platform administrators review plants and workspaces,
manage settings, inspect delivery health and send outreach.

## Where

- `src/pyracast/platform_admin/` — `site.py` (`PlatformAdminSite`), `records.py` (read-only
  models), `first_page.py`, `health.py`, `operations_page.py`, `plant_review.py`,
  `market_collection.py`, `market_rules.py`, `grid_review.py`, `weather_withdrawal.py`,
  `layout_views.py`, `trial_setup_views.py`, `sales_packs.py`, `outreach.py`.
- `src/pyracast/accounts/console_proof.py` — recent second-factor console proof window.

## How it works

1. Only an active staff superuser with a live second factor enters; every view mounts through
   `pyracast.platform_admin.site.PlatformAdminSite`, which enforces `console_proof.py` on all
   console views except its explicit proof and passkey enrolment routes
   ([proof windows](../ARCHITECTURE.md#authentication-and-sessions)). No sign-in form exists.
2. Overview (`first_page.py`), plant lists (`src/pyracast/regions/customer_order.py`) and
   Operations read [delivery health](delivery-health-check.md) via `health.py` without external
   calls.
3. Operators manage market collection, plant approval/EIC checks
   ([plant-onboarding-and-approval.md](plant-onboarding-and-approval.md)), layout declarations
   (`layout_views.py`), weather withdrawals (`weather_withdrawal.py`), weather-grid height
   reviews (`/admin/weather-grid/`), market rules (`market_rules.py`), retrospective renewals
   ([retrospective-values.md](retrospective-values.md)), trial setup (`trial_setup_views.py`),
   Verified Evidence / CFO Trial Approval Packs (`sales_packs.py`) and outreach/offers
   ([email-transport.md](email-transport.md), [company-offers.md](company-offers.md)).

## Must hold

- **Gate parity:** the admin flag in `src/pyracast/api/session.py` must match the console gate,
  or `/admin/` and `/app/` redirect loop. Console proof runs from proof time (not last use),
  ends early if its passkey is removed or a credential changes elsewhere, and re-prompts inline
  on expired form submit.
- **Read-only records and exclusions:** `records.py` exposes metadata only (never forecast or
  meter values) and excludes accounts, addresses, second factors, sessions and
  `PortfolioFeedToken`. Times render in Türkiye time; weather grid, runs and account stay in
  labelled UTC.
- **Support-visit blocks:** live [support visits](support-visit.md) block console controls for
  market collection, plant connection/reconnection, weather authority and grid review, market
  rules, workspace designation, trial roles/adoption, outreach and call records in every
  session of that operator.
- **Operational guards:**
  - Market-collection Stop and Reopen both require an operator, a valid reason and the
    displayed version; Stop additionally requires zero active subscriptions and deletes
    nothing. Rechecking a stopped unit keeps daily collection stopped until a subscriber
    returns.
  - Turning a plant's [forecast delivery](forecast-email.md#settings) off takes effect at
    midnight — except during a [restore hold](host-supervision-and-alerting.md#backups), when
    it applies immediately — and is refused while an accepted offer covers later days; turning
    it on is immediate. Internal workspaces use spare capacity, stay off ordinary alarms, buy
    no weather on moves and may have approved plants [emptied](plant-trash-and-restore.md).
  - Sales packs (`sales_packs.py`) serve HTML/XLSX/JSON with `Cache-Control: private, no-store`
    and return 422 when prerequisites are missing.
  - Weather-grid height changes require a permanent disposition (actor, time, reason) for that
    exact pair; cell moves without height change do not.
  - Only console operators may confirm an EIC failing solely its check character; stale forms
    never clear new refusals. Unseen internal plants default to net-export without asking.
  - Workspace, account, incident and point changes write admin history; plant changes write
    [audit events](audit-trail.md).

## Check

`pyracast inspect_weather_grid_changes --json` lists weather-grid transitions.
