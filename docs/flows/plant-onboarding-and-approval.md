# Adding and approving plants

How a workspace administrator registers a solar plant and a platform administrator reviews and
approves it in the console.

## Where

- `src/pyracast/plants/registration_rules.py`, `src/pyracast/regions/zone_outlines/` —
  defaults, boundary check and atomic registration.
- `src/pyracast/metering/directory_search.py`, `directory_reconcile.py` — public directory
  lookup and post-registration name reconciliation.
- `src/pyracast/plants/known_plants/review.py`, `known_plants.json` — public-record
  comparison card.
- `src/pyracast/platform_admin/plant_review.py`, `production_review.py` — console review,
  4-state EIC approval summary and documentary evidence.
- `web/src/features/portfolio/site-location.ts`, `coordinate-field.tsx`,
  `found-plant-review.tsx` — onboarding wizard, map-URL/pair parsing and map links.

## How it works

1. A plant chosen on the public site pre-opens search in the same tab after sign-up; a single
   exact EIC match opens in-place found-plant review. Unlisted or fact-less plants walk the
   multi-step wizard (`POST /api/tenants/<id>/sites/preview/` returns derived defaults and
   assumed azimuths so the UI keeps no copy of `registration_rules.py`).
2. Coordinate fields (`coordinate-field.tsx`, `site-location.ts`) accept pasted Google Maps,
   OpenStreetMap, Apple Maps and Yandex URLs or `lat, lon` pairs and show external map links.
   Coordinates round half away from zero to six decimals; points outside `zone_outlines/` are
   refused and timezone derives server-side.
3. Location, plant, technical details, capacity/layout and initial regime commit atomically
   (`register_plant`). Licensed EICs are proposed without directory locks; agreeing to the
   registered name lets `directory_reconcile.py` finish the Settings receipt on a single match.
   Pre-approval production files re-read under approved details after approval (never blocking
   approval, but returning to human review or refusal if a new question, warning, unit change
   or extra refused row appears; [production-values.md](production-values.md)).
4. Console review (`plant_review.py`) renders one snapshot combining declarations, market
   identity, 4-state EIC summary (`connected`, `accepted`, `matched`, `not_connected` in
   `production_review.py`), and the public-record verdict. First approval opens forecast-email
   Settings and auto-starts delivery only for eligible ordinary plants with no prior off
   setting ([forecast-email.md](forecast-email.md#settings)); moved locations return an
   approved plant to review.

## Must hold

- **Snapshot digest lock:** approval and rejection recheck the full review-card digest under
  lock (including other-workspace count and review round); any change refuses the decision
  and shows fresh evidence. `region_approved` records nullable `market_code` plus optional
  `public_record`, while `region_rejected` records `reason` plus optional `public_record`
  ([audit-trail.md](audit-trail.md)). Approval never silently overwrites customer figures.
- **Zero-export and AC rules:** zero-export plants are refused. Inverter AC is optional on
  review (assumed from agreement power on own-site plants; forecasts never exceed it).
- **Evidence and EIC precedence:** a live connection takes precedence and approval leaves open
  proposals untouched. Licence-and-sales declarations need documentary evidence, a live
  connection, or (on first approval) an unrestricted local match; pending reconnection alone
  is insufficient.
- **Tenant privacy on shared EIC:** another active non-internal workspace holding the same
  code does not block approval; the console warns the operator that both plants stay isolated
  and never names the other firm to the requester.
- **Notifications and idempotency:** decisions mail verified workspace administrators (never
  just the last submitter). Reject and suspend require a customer-visible reason; repeated
  decisions record and mail nothing. Readiness reasons come from
  `src/pyracast/method_forecasts/readiness.py`.
