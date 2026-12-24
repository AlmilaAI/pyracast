# Adding and approving plants

A workspace administrator adds a site (a location with its plant); the platform administrator reviews it in
the console. Owned by `src/pyracast/regions/`, `src/pyracast/plants/` and `src/pyracast/platform_admin/`.

## Adding a site
- A location is the workspace plus coordinates rounded half away from zero to six decimals; plants in the
  recycle bin do not hold it. Another plant's pending move blocks only another move there, not a new site.
- Registration follows a five-screen flow (`where` → `mount` → `licence` → `size` → `review`; a stored site
  without a plant starts on `mount` with `name` first). Server rules (`src/pyracast/plants/registration_rules.py`)
  derive panel arrays, tilt/azimuth defaults, measurement basis, export/inverter capacities, unlicensed seller
  and unlicensed distribution grid level; `POST /api/tenants/<id>/sites/preview/` previews those derived values
  and forecast eligibility before submission (`array_overrides` apply only to roof and fixed-ground arrays;
  tracker assumptions stay read-only and are corrected through support).
- The review step takes the inverter AC optionally. Where the plant feeds its own site first, the agreement
  power is assumed until one is given; elsewhere it stays unknown, since the export limit is no substitute.
- The review and pending summary read ordered reasons from `src/pyracast/method_forecasts/readiness.py`.
  Missing production data appears alongside dated layout problems. Administrators can correct inputs;
  viewers see who can act.
- The location, its plant, its technical details, its initial capacity/layout/equipment rows and its initial
  licence-and-sales row are created in one atomic transaction (`register_plant` → `create_plant`); an optional
  licensed EIC code is proposed in the same transaction without connecting until accepted
  ([epias-collection](epias-collection.md)). Points outside `src/pyracast/regions/zone_outlines/` are refused,
  and the server derives the time zone.
- Registration and Settings find that code by the plant's registered name
  (`src/pyracast/metering/directory_search.py`). A search reads only the held real-time list, where a proposal is
  matched; it asks the market nothing and stores nothing.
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
- A changed Solcast site or a moved location returns an approved plant to review; changed technical details
  take effect at once ([plant-details](plant-details.md)). Settings lets the administrator confirm, correct or
  withdraw a code before or after approval. Cancelling a correction keeps the proposal and any confirmation.
  After approval the dispatcher attempts connection while the confirmed local evidence still matches.
  An existing connection continues until a switch succeeds.
- One snapshot supplies the review page, declarations and market identity.
  Approval rechecks them under lock, with or without a site. A change refuses the submission and presents
  the current evidence for review. The approval event records that market identity or its absence.
- A live connection takes precedence. A separate pending replacement remains outside that approval.
  Approval leaves open EIC proposals untouched.
- A licence-and-sales declaration requires documentary evidence or a live market connection. For first
  approval an unrestricted local match also qualifies, even before confirmation. Pending reconnection
  alone is insufficient. Use of the same code by other plants has no effect on approval.
- The approver checks two things no calculation finds: the panels' direction, and the inverter AC, without
  which a recorded partial outage does not lower a new plant's forecast at noon.
- Approval needs no Solcast site. With one, it needs a validation under the account's current key and queues
  the first forecast collection ([solcast-collection](solcast-collection.md)).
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
- Plant review displays Licence and sales with regulatory warnings and the workspace's market participant;
  platform administrators record documentary regime evidence and correct unlicensed grid levels there.
