# Change requests

Members propose production values or outage changes; administrators decide (`src/pyracast/change_requests/`).

- A request changes no calculation input until approved; administrators edit directly and cannot propose.
- Submission is idempotent per membership and key; the same key with other content is refused.
- Pending requests per member and plant are capped (`pyracast.change_requests.policy.PENDING_LIMIT`).
- Production proposals enforce the same post-change coverage rule on submission (`production_partial_hour_coverage`)
  and on approval. Approval needs the fingerprint returned with the detail (fingerprinting heads across each
  item's enclosing local hour) and compares it under locks before it
  revalidates, so anything changed after reading—including a sibling quarter or provider reading in the same
  hour—is refused as stale (`review_context_changed`), and a fresh fingerprint that now breaks coverage is
  refused as `request_conflict`.
- Approval runs the same operation as a direct edit, acting as the administrator; the request keeps its
  proposer ([production-values](production-values.md)).
- The review marks a proposed value above the plant's capacity; approving it is the confirmation a direct
  edit asks.
- A repeated decision returns the first; an opposite one or a withdrawn request is refused. Rejection needs a
  reason, a proposal does not; of outage requests only the cancellation of a wrong record offers one. A decided request shows the context frozen at its decision.
- Requests of a plant in the recycle bin are invisible and do not count.
