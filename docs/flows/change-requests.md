# Change requests

How workspace viewers propose production-value or outage edits and workspace administrators
decide them.

## Where

- `src/pyracast/change_requests/operations.py` — submission, approval, rejection and
  withdrawal.
- `src/pyracast/change_requests/policy.py` — `PENDING_LIMIT` and coverage/staleness rules.
- `src/pyracast/change_requests/preparation.py`, `queries.py` — review fingerprints and
  visibility queries.

## How it works

1. Viewers submit production or outage proposals (administrators edit directly and cannot
   propose). A proposal changes no calculation input until approved.
2. Approval runs the same write operation as a direct administrator edit while preserving the
   original proposer ([production-values.md](production-values.md),
   [outage-management.md](outage-management.md)).
3. Decided requests freeze the review context at decision time; rejection requires a reason
   (only cancelling a wrong outage offers a reason on proposal).

## Must hold

- **Idempotency and pending cap:** submissions are idempotent per `(membership, key)` (same
  key with different payload fails) and capped per member and plant by
  `pyracast.change_requests.policy.PENDING_LIMIT`.
- **Coverage and staleness fingerprint:** production proposals enforce
  `production_partial_hour_coverage` on submission and approval. Approval requires the detail
  fingerprint (covering heads across each item's enclosing local hour) and checks it under
  locks before revalidating: any intervening change (including a sibling quarter or provider
  reading in that hour) fails with `review_context_changed`; a fresh fingerprint that now
  breaks coverage fails with `request_conflict`.
- **Capacity confirmation:** review flags proposed values above plant capacity; approving
  serves as the confirmation required for a direct edit.
- **Decision finality and bin visibility:** repeating a decision returns the first; opposite
  decisions or withdrawn requests are refused. Requests for a trashed plant are invisible and
  do not count toward `PENDING_LIMIT`.
