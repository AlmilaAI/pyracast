# Adding and approving plants

A workspace administrator adds a site (a location with its plant); the platform administrator reviews it in
the console. Owned by `src/pyracast/regions/`, `src/pyracast/plants/` and `src/pyracast/platform_admin/`.

## Adding a site
- A location is the workspace plus coordinates rounded half away from zero to six decimals; plants in the
  recycle bin do not hold it. Another plant's pending move blocks only another move there, not a new site.
- Registration starts on `"Which plant?"`, searching the held real-time list by name or EIC code with
  public facts from `src/pyracast/plants/known_plants/known_plants.json`. A match with known facts opens one
  in-place review screen (`found`); unlisted, unlicensed or fact-less plants follow the five-screen flow
  (`where` → `mount` → `licence` → `size` → `review`; a stored site starts on `mount` with `name` first).
  `src/pyracast/plants/registration_rules.py` derives defaults, validates optional `scheme` and
  `scheme_ends_on` via regime rules, and `POST /api/tenants/<id>/sites/preview/` previews them
  (`array_overrides` apply only to roof and fixed-ground arrays; tracker assumptions change via support).
- The review step takes inverter AC optionally (assumed from agreement power for own-site plants, never
  limiting the forecast; unknown elsewhere). Zero-export plants are refused.
- Review and pending summaries read ordered reasons from `src/pyracast/method_forecasts/readiness.py`.
- Location, plant, technical details, capacity/layout/equipment and initial regime (including optional
  `scheme` and `scheme_ends_on`) commit atomically (`register_plant` → `create_plant`). A licensed EIC is
  proposed in the same transaction without touching directory locks; when the person agreed to the
  registered name shown beside the code, the proposal records that agreement (`agreed_*`) and the ordinary
  background check (`src/pyracast/metering/directory_reconcile.py`, also run between slow dispatcher rounds)
  completes the Settings receipt if it finds one entry matching that name (outer and repeated spaces
  ignored). Points outside `src/pyracast/regions/zone_outlines/` are refused; the server derives the time
  zone.
- Search (`src/pyracast/metering/directory_search.py`) reads only the held real-time list and static public
  catalog, never tenant data.
- Until a plant is first approved, also after a refusal, the Forecast tab shows the submitted record in the
  plant's `display_units` with what a forecast still needs. Production only says when it opens; in the first
  review of a plant that needs a file it takes the file, which is saved after approval
  ([file imports](production-values.md#file-imports)). No error of a file may stop an approval.

## Review
- A plant or location change in review is a step waiting for the platform administrator, listed with the
  time it was sent; the steps' alert is the only notice of a submission.
- Only the console decides. The customer corrects a rejected plant in Settings, its location by a change
  request, and sends it for approval again.
- The first approval also switches the [forecast email](forecast-email.md) on.
- A moved location returns an approved plant to review; changed technical details
  take effect at once ([plant-details](plant-details.md)). Settings lets the administrator confirm, correct or
  withdraw a code before or after approval. Cancelling a correction keeps the proposal and any confirmation.
  After approval the dispatcher attempts connection while the confirmed local evidence still matches.
  An existing connection continues until a switch succeeds.
- One snapshot supplies the review page, declarations and market identity.
  Approval rechecks them under lock. A change refuses the submission and presents
  the current evidence for review. The approval event records that market identity or its absence.
- A live connection takes precedence. Approval leaves open EIC proposals untouched.
- A licence-and-sales declaration requires documentary evidence or a live market connection. For first
  approval an unrestricted local match also qualifies, even before confirmation. Pending reconnection
  alone is insufficient. Use of the same code by other plants has no effect on approval.
- The approver checks two things no calculation finds: the panels' direction, and the inverter AC, without
  which a recorded partial outage does not lower a new plant's forecast at noon.
- Approval needs a declared plant.
- Reject and suspend need a reason the customer reads. Each decision mails the workspace administrators; a
  repeated one records and mails nothing.
- Approval forms identify connected meters or qualifying proposals by code, registered name and IDs;
  pending replacements are listed separately.
- Workspace administrators confirm the registered name of one unrestricted real-time match with at
  most one settlement result. Local evidence drives approval and confirmation; versions cover
  visible state, receipts bind submissions to displayed proposals through live connection changes
  and private evidence pins code, name and IDs. Withdrawal ends consent; changed or lost matches
  replace offers; equivalent checks, delayed refreshes, administrator changes and learned settlement
  IDs keep it. Pending retries pause activation; manual refusal alone keeps matching offers.
- Plant review displays Licence and sales with regulatory warnings; platform administrators record
  documentary regime evidence and correct unlicensed grid levels there.
