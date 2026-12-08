# Adding and approving plants

A workspace administrator adds a site (a location with its plant); the platform administrator reviews it in
the console. Owned by `src/pyracast/regions/`, `src/pyracast/plants/` and `src/pyracast/platform_admin/`.

## Adding a site
- A location is the workspace plus coordinates rounded half away from zero to six decimals; plants in the
  recycle bin do not hold it. Another plant's pending move blocks only another move there, not a new site.
- Site creation has no idempotency key: a retry after a lost answer fails as a duplicate location.
- The location, its plant and its details are created in one transaction. Points outside
  `src/pyracast/regions/zone_outlines/` are refused, and the server derives the time zone.

## Review
- Only the console decides; the customer can only resubmit a rejected plant, which returns it to review.
- A changed Solcast site or a moved location returns an approved plant to review; changed technical details
  take effect at once ([plant-details](plant-details.md)).
- Approval activates exactly the declaration the operator saw; a change since the page opened refuses it.
- Approval needs no Solcast site. With one, it needs a validation under the account's current key and queues
  the first forecast collection ([solcast-collection](solcast-collection.md)).
- Reject and suspend need a reason the customer reads. Each decision mails the workspace administrators; a
  repeated one records and mails nothing.
