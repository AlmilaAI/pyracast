# Recycle bin

Trashing, restoring and permanently purging plants and workspaces, the record each final deletion
leaves, and emptying approved internal test plants.

## Where

- `src/pyracast/trash.py` — soft-delete, restore, `RETENTION`, `_delete_plant_records` and
  bounded purge cycle.
- `src/pyracast/workspace_deletion.py` — a workspace with all its plants, in one act.
- `src/pyracast/deletion_record.py` — what stays of a final deletion.
- `src/pyracast/platform_admin/deletion.py` — the console pages.
- `src/pyracast/api/trash.py` — workspace trash and restore endpoints.
- `src/pyracast/purge_warning.py` — pre-purge warning emails to workspace administrators.
- `src/pyracast/plant_reset.py` — `reset_plant` / `empty_plant` for approved internal test
  plants.

## How it works

1. **Trash:** stops the plant's collection, forecast email and own meter subscription in one
   transaction, retires open EIC work, deactivates official unit subscriptions and cancels
   pending review notices. Shared weather and shared meter feeds survive; other workspaces
   holding the same EIC continue uninterrupted.
2. **Restore:** allowed until the recorded purge date (initial retention in
   `pyracast.trash.RETENTION`) while no other workspace plant occupies the location. Cancels
   pending purge warnings, revives no stale jobs, restarts forecast email from restore, and
   rechecks interrupted EIC proposals or marks previously enabled meters for local
   reconnection.
3. **Purge:** starts at the instant restore refuses, deleting children before parents via
   `_delete_plant_records` without Django cascades (including `IncidentAcknowledgement` before
   `IncidentRevision`). Each cycle's work is bounded and resumes first next cycle.
   Purge detaches [private comparisons](platform-console.md) without disabling released links.
4. **Workspace (operators only):** `delete_workspace` bins every plant with the workspace's own
   `Tenant.deleted_at`; a plant binned before keeps its date and is not brought back with the
   others. Members lose the workspace at once and keep their memberships for the restore. Open
   invitations, feed tokens and support visits end for good. `purge_workspaces` runs before the
   purge of plants: it marks a due workspace and its plants, and removes the workspace once its
   last plant is gone. Offers, invoices and sent mail stay.
5. **Delete permanently now (operators only):** `purge_now` and `purge_workspace_now` only set the
   purge mark; the same cycle does the work. The page asks for the name with its number, who asked,
   and a passkey confirmation.
6. **Empty test plant (`plant_reset.py`):** deletes production, outages, forecasts and
   forecast emails in one transaction using `_delete_plant_records`, while preserving the
   plant, facts, EIC connection, users, history and shared weather.

## Must hold

- **EIC reconnection and consent across trash:** the deletion record pins any interrupted
  proposal and valid confirmation (operator checks alone supply neither). Operator stops and
  voluntary removals survive restore. On restore, an interrupted proposal takes precedence
  over pending reconnection, but confirmation carries over only if code, known IDs and
  registered name still match ([epias-collection.md](epias-collection.md)). Automatic
  reconnection awaits operator verification of both IDs in the console
  ([platform-console.md](platform-console.md)); changed, missing or ambiguous evidence ends
  consent.
- **Record of a final deletion:** written with the purge mark, before anything is gone, so an
  interrupted purge leaves exactly one per plant. It is a console `LogEntry` plus a `data_deleted`
  security line, nothing trims it, and it is listed under Settings. Who asked is operator-only: it
  travels in the console's history, never in `AuditEvent`.
- **Accepted offers:** a running accepted offer refuses every deletion by us, never the firm's own.
- **A deleted workspace changes only by its restore or its final deletion:**
  `authorize_under_lock` refuses everything else, for operators too. A new way into a workspace
  must read `active_workspace`; a new link to `Tenant` needs a rule in `workspace_deletion.py`.
- **Lock order:** operator, support visits, workspace, locations, plants.
- **Database-restore grace window:** lifting a database restore's hold extends any purge due
  within a week, a workspace's with its plants', and resends the purge warning
  ([backups](host-supervision-and-alerting.md#backups)).
- **Purge atomicity and privacy:** a forgotten child table fails at commit on a deferred
  foreign key ([ARCHITECTURE.md](../ARCHITECTURE.md#database)). Purge scrubs addresses and
  links from notices while preserving transmission outcomes; a live forecast sender defers
  deletion of its plant until it finishes or disconnects. Purge never waits on
  `purge_warning.py`, and mail already in flight keeps its lease for the original sender.
- **Empty-plant guards (`reset_plant`):** allowed only on approved plants of internal
  workspaces with no offer, no comparison sent or queued, and no forecast email ever sent to
  an address outside workspace members and platform administrators (refused whenever a past
  delivery retains a recipient count whose addresses were purged, since external recipients
  cannot be ruled out). Running calculations find their row gone and store nothing.
