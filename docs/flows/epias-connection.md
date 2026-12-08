# Connect production by plant EIC

The workspace declares the plant's EIC with its technical details. The declaration transaction records a directory check for the current revision. The metering worker reads the market directories and holds the matching evidence for reconciliation after approval. A current approved configuration can collect with or without a solar provider site.

## Entry points

- On the console plant review at `/admin/plants/{region_id}/`, the Production data row shows the current EIC result and applicable recovery controls. An enabled feed under review shows the current and found IDs by directory and offers Use this match. The connection panel shows the held identity and Disconnect while enabled.
- Connect, Reconnect, Retry and Disconnect use the same confirmation guard as plant approval. An operator with a passkey confirms with that passkey within the console write window. An account with no passkey uses the existing code confirmation. Connect, Reconnect and Retry commit an instruction and return to the focusable Production data heading with the current status. A background check verifies the requested IDs and EIC against fresh directory evidence. Refresh reads the outcome.
- `GET /api/tenants/{t}/regions/{r}/plants/{p}/production-source/` admits active workspace members and named, scoped support visits. Application authorization is checked again. The answer contains two nonnullable booleans, `connected` and `update_failed`.
- The metering cycle reconciles current evidence, keeps eligible collection slots in PostgreSQL and admits market requests across production, directory and plan work on the shared account. See [Production collection](epias-collection.md) and [Dispatcher cycle](dispatcher-cycle.md).

## Ownership and recovery

The realtime and settlement directories use separate IDs. A unique realtime match can connect automatically with a unique settlement match or with settlement discovery pending. Multiple matches preserve candidate names, IDs and namespaces for the console. A live manual instruction reserves that decision for its verified completion.

Bootstrap selects the applicable nonempty declaration before limiting each batch. A submission applies when it names the current configuration as its base, or has no base before the first approval. Otherwise the current configuration supplies the declaration.

Under the dedicated transaction-scoped EIC lock, the writer rereads the active plant, its current declaration and configuration, and other claimants. Ownership compares the full normalized EIC. An enabled owner takes precedence. Competing current declarations wait for a platform decision. If the last retained owner belongs to another workspace, verified Connect establishes the handover. The connection, identity revision, event and initial collection jobs commit together. Each connection event names who acted (`ActedBy`) through its actor and `origin`: `system` with no actor for an automatic connect, `platform` with the administrator for a verified Connect, Reconnect or console disconnect, `workspace` or `support_visit` with the person for a code save or a recycle-bin move. A disconnect also names its `cause`: `plant_code_changed`, `code_removed`, `operator` or `bin`.

Disconnect records a manual hold and supersedes open jobs. A verified Reconnect, a verified replacement selected in the console, or a declaration that moves away from the held EIC releases the hold. Unrelated saves, trash and restore retain it. An explicit clear or a different declared EIC disables the prior feed before the replacement configuration can queue work. A blank declaration or a correction from blank to the held EIC preserves an enabled feed and the existing plan mapping. A Reconnect, a corrected typing error that never connected, or a new realtime ID for the same plant EIC keeps the plan link and its confirmed basis once discovery checks the new revision; a move to another EIC, or the EIC connected by another plant in between, starts a new link. Saved snapshots and connection revisions remain available under their original identity rules. A Reconnect to the same meter keeps its meter period (see [Production collection](epias-collection.md)): collection, outage detection and settlement evidence go on from where they were; a new realtime ID, a replaced settlement ID or the EIC connected by another plant in between starts a new period. Connection revisions are append-only per EIC.

Restoring a blank-declared legacy feed exposes Reconnect for the saved realtime identity. A completed mismatch on a held declared EIC can show a new realtime ID for explicit selection. Connecting that candidate verifies fresh directory evidence before replacing the identity and releasing the hold.

A stale declaration, connection revision or lost operator authority cancels an outstanding instruction. The worker reports verification errors on the production row. An account pause defers provider work while the instruction stays queued. A same-identity check preserves existing connection revisions and jobs. A unique settlement ID can fill a missing ID, and conflicting positive evidence is shown for platform review.

## Workspace status

`update_failed` describes the latest eligible previous-day realtime update for the enabled identity and current configuration. The job's scheduled date is interpreted in market time. The newest eligible job replaces earlier failures, and pending history and ordinary settlement publication do not count as a failed update. Old identities and superseded jobs are excluded. The production screen can keep this answer during an HTTP refresh failure and provides its normal retry.

The console counts distinct local days with current eligible readings and marks file days using observation-import events and CSV-created IDs. It displays directory evidence and other claimant links only within the platform console.

## Tests

- `tests/test_admin_epias.py` and the authenticated admin browser cover approval text, recovery controls, committed verification and file days.
- `tests/test_console_actions.py` checks that queued verification returns to the production status and rejected actions show operator-facing messages.
- `tests/test_epias_api.py` and the support browser cover current daily status, tenant scope and read-only support access.
- `tests/test_eic_lookup.py` covers declaration revisions, ownership and delayed verification. `tests/test_production_range.py` covers collection eligibility.
