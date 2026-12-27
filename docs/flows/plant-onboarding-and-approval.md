# Adding and approving plants

A workspace administrator adds a site (location plus plant); the platform administrator reviews it in the
console. Owned by `src/pyracast/regions/`, `src/pyracast/plants/` and `src/pyracast/platform_admin/`.

## Adding a site
- A plant picked on the homepage opens its search in the same tab after signup and workspace setup, and
  a single exact code match opens the review for the workspace administrator to complete.
- A location is the workspace plus coordinates rounded half away from zero to six decimals; trashed plants
  do not hold it. A pending move blocks only another move there, not a new site. Points outside
  `src/pyracast/regions/zone_outlines/` are refused; the server derives the time zone.
- Registration starts on `"Which plant?"`, searching the held real-time list by name or EIC with public
  facts from `src/pyracast/plants/known_plants/known_plants.json` (`src/pyracast/metering/directory_search.py`
  never reads tenant data). A match with known facts opens one in-place review screen (`found`); unlisted,
  unlicensed or fact-less plants use five screens (`where` → `mount` → `licence` → `size` → `review`; a
  stored site starts on `mount`). `src/pyracast/plants/registration_rules.py` derives defaults and validates
  optional `scheme`/`scheme_ends_on`; `POST /api/tenants/<id>/sites/preview/` previews them (`array_overrides`
  apply only to roof and fixed-ground arrays; tracker assumptions change via support). The preview answers
  what it assumed, compass azimuths included, so the screen keeps no copy of those rules.
- Review takes inverter AC optionally (assumed from agreement power on own-site plants, unknown
  elsewhere; a forecast never exceeds it). Zero-export plants are refused. Readiness reasons come from
  `src/pyracast/method_forecasts/readiness.py`.
- Location, plant, technical details, capacity/layout/equipment and initial regime commit atomically
  (`register_plant` → `create_plant`). A licensed EIC is proposed in the same transaction without directory
  locks; agreeing to the registered name records `agreed_*` so `src/pyracast/metering/directory_reconcile.py`
  (also run between slow dispatcher rounds) completes the Settings receipt on a single name match.
- Before first approval, and after a refusal, Forecast shows the submitted record in `display_units` and
  what forecasts still need. Production takes an initial file when required, saved after approval
  ([file imports](production-values.md#file-imports)); file errors never block approval.

## Review
- A plant or location change in review waits for the platform administrator, listed with its submission
  time; the waiting-steps alert is the only notice. Only the console decides; customers fix rejected plants
  in Settings (locations via change requests) and resubmit.
- First approval switches the [forecast email](forecast-email.md) on for the member who added the plant,
  else (a plant we added in a support visit) for the company's verified administrator. It stays off for an
  internal workspace, a saved schedule, or an administrator account of ours; the approval card says when
  nobody would get it (`notifications/first_schedule.py`). A moved location returns an approved
  plant to review; changed technical details take effect immediately ([plant-details](plant-details.md)).
  Settings lets administrators confirm, correct or withdraw a code before or after approval; cancelling a
  correction keeps the proposal and confirmation. After approval the dispatcher connects while confirmed
  evidence still matches; an existing connection continues until a switch succeeds.
- One snapshot supplies the review page, declarations, market identity and public-record comparison
  (`src/pyracast/plants/known_plants/review.py`). Approval and rejection recheck the full card digest under
  lock (including other-workspace count and review round); any change refuses the decision and displays
  current evidence. Both record market identity and what the card showed (inverter power included) in one
  audit entry.
- Waiting lists and the overview queue show each pending plant's public-record verdict (`Agrees with
  record`, `Record incomplete`, `Differs (N)` or `No record`). Records missing location, licence power or
  storage when named `DGES`/`Depolamalı` read `Record incomplete` and list those facts first to check;
  `Differs` rewords the press to `Approve despite the differences`. Full details stay collapsed below;
  approval never silently replaces the firm's figures. After approval, a link opens the next waiting plant.
- A live connection takes precedence; approval leaves open EIC proposals untouched.
- A licence-and-sales declaration needs documentary evidence, a live market connection or (for first
  approval) an unrestricted local match even before confirmation; pending reconnection alone is
  insufficient. Without any of them the approval asks for the checked document's kind and number and stores
  it with the approval or not at all. Same-code use elsewhere does not block approval; if another active non-internal workspace
  holds the code, the console flags the list and warns on the review page that both keep separate plants and
  neither sees the other's, without ever naming that firm to the asking firm.
- The approval names the workspace's verified administrator, whom the decision mail reaches, not the last
  submitter, who may be the operator; the location opens a satellite map.
- The approver checks panel direction and inverter AC (without which partial outages do not lower noon
  forecasts on a new plant). Approval needs a declared plant; reject and suspend need a customer-visible
  reason. Each decision mails workspace administrators; repeated decisions record and mail nothing.
- Approval forms identify connected meters or qualifying proposals by code, registered name and IDs;
  pending replacements appear separately. Workspace administrators confirm one unrestricted real-time match
  with at most one settlement result; local evidence, versions, receipts and private IDs pin consent across
  refreshes and live switches. Plant review displays Licence and sales warnings and lets operators correct
  unlicensed grid levels and, on approved plants, record further documentary evidence.
