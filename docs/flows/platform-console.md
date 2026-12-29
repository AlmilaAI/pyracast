# Platform console

## Where

- `src/pyracast/platform_admin/` — `site.py` mounts all routes, including
  `proof_requests.py` under Emails.
- `src/pyracast/accounts/console_proof.py` — recent second-factor console proof window.

## How it works

1. Only an active staff superuser with a live second factor enters; every view mounts through
   `pyracast.platform_admin.site.PlatformAdminSite`, which enforces `console_proof.py` on all
   console views except its explicit proof and passkey enrolment routes
   ([proof windows](../ARCHITECTURE.md#authentication-and-sessions)). No sign-in form exists.
2. Overview (`first_page.py`), plant lists (`src/pyracast/regions/customer_order.py`) and
   Operations read [delivery health](delivery-health-check.md) via `health.py` without external
   calls.
3. Operators manage [plant approval](plant-onboarding-and-approval.md), market and weather
   settings, [renewals](retrospective-values.md), trials, sales packs,
   [outreach](email-transport.md) and [offers](company-offers.md).
4. **Private comparisons.** The public intake checks no plant or account. Submitted requests
   appear in Emails and the morning task list by count. Check authority, review the customer
   page and release once. Copy the link immediately or open the email draft. Replacement
   disables the previous link. Nothing goes to the requester automatically.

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
- **Comparison requests:** require a passkey outside support visits. Both preview and release
  restrict the market code to internal plants or the requester’s memberships. Confirm missing
  codes. Verify authority before copying a reply or marking a request as waiting, even for
  untracked plants. Only settled, ready figures can be released. Review changed figures again.
  The snapshot survives plant deletion. See
  `src/pyracast/outreach/proof_lifecycle.py` and `src/pyracast/retention.py` for disposal.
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
See `tests/test_proof_requests.py` for private comparisons.
