# Audit trail

Which record a write leaves: events (`src/pyracast/regions/audit.py`, `src/pyracast/plants/events.py`),
logs (`src/pyracast/accounts/audit.py`), [admin history](platform-console.md), [visits](support-visit.md).

- Write an event in the change's own transaction, so it exists only for a committed change. Each action
  declares its detail keys and types; an undeclared action or key fails before the insert.
- `region_approved` stores the binding ID and `market_code`, each nullable. Market evidence includes
  the code, registered name, real-time and settlement IDs, and either a connection revision or a
  proposal ID, state and acceptance origin. It excludes candidate lists and other workspaces.
- Only the trash purge deletes events; account erasure leaves them pointing at the anonymized account.
- Security events are log lines, never rows, with only their declared details and an address only as a keyed
  hash. A change logged inside a transaction is written at its commit; refusals are written at once.
- The production bucket for security lines (`infra/terraform/monitoring.tf`) takes only lines of the
  application containers with the security logger's prefix: a new line format or container name loses them.
