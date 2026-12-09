# Change requests

Members propose production values or outage changes; administrators decide (`src/pyracast/change_requests/`).

- A request changes no calculation input until approved; administrators edit directly and cannot propose.
- Submission is idempotent per membership and key; the same key with other content is refused.
- Pending requests per member and plant are capped (`pyracast.change_requests.policy.PENDING_LIMIT`).
- Approval revalidates under locks and needs the fingerprint returned with the detail, so an administrator
  never approves values that changed after reading them.
- Approval runs the same operation as a direct edit, acting as the administrator; the request keeps its
  proposer ([production-values](production-values.md)).
- A repeated decision returns the first; an opposite one or a withdrawn request is refused. Rejection needs a
  reason. A decided request shows the context frozen at its decision.
- Requests of a plant in the recycle bin are invisible and do not count.
