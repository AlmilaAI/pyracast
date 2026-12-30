# Audit trail

Durable records left by plant mutations, account/security actions, console operations and
support visits.

## Where

- `src/pyracast/regions/audit.py` — `AuditEvent` schemas (`AUDIT_DETAILS`,
  `PUBLIC_RECORD_AUDIT`) and `record_audit`.
- `src/pyracast/plants/events.py` — plant-level audit helpers.
- `src/pyracast/accounts/audit.py` — `SecurityEvent` structured log events and `CHANGE_EVENTS`.
- `infra/terraform/monitoring.tf` — production log sink routing security lines.
- Related: [platform-console.md](platform-console.md) (admin history),
  [support-visit.md](support-visit.md) (visit action log).

## How it works

1. Plant mutations call `record_audit` inside the change's own transaction, validating action
   names and detail shapes against `AUDIT_DETAILS` (plus declared optional shapes for
   `region_approved`/`region_rejected` `public_record`, `region_suspended` `location_error`,
   and superseded location rejections).
2. Security actions emit `SecurityEvent` lines (including credential, MFA, workspace and
   `FEED_TOKEN_*` / `FEED_AUTH_FAILED` events) via the security logger; change events flush on
   transaction commit while refusals write immediately.

## Must hold

- **Transaction integrity:** `AuditEvent` rows exist only for committed writes; undeclared
  actions or keys fail before insert.
- **Privacy in audit details:** `region_approved` stores nullable `market_code` (and optional
  `public_record`), while `region_rejected` stores `reason` (and optional `public_record`,
  never `market_code`). `public_record` carries an integer `other_workspaces` count, and audit
  records never store candidate lists or other workspace names. `delivery_ended.asked_by` is
  operator-only and must never appear on workspace screens.
- **Retention and erasure:** only trash purge deletes `AuditEvent` rows; account erasure keeps
  them pointing at the anonymised account ID. What stays of a purged plant or workspace is its
  [deletion record](plant-trash-and-restore.md#must-hold).
- **Security log contract:** security events are log lines, never DB rows, carrying only
  declared details and keyed email hashes. The production sink in
  `infra/terraform/monitoring.tf` filters on application container names and the security
  logger prefix; changing either drops lines from the bucket.
