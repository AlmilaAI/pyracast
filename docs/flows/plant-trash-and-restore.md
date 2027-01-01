# Recycle bin

Trashing, restoring, permanently purging plants and emptying approved internal test plants.
Workspaces, final deletions and their record: [console-deletion.md](console-deletion.md).

## Where

- `src/pyracast/trash.py` — soft-delete, restore, `RETENTION`, `_delete_plant_records` and
  bounded purge cycle.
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
4. **Empty test plant (`plant_reset.py`):** deletes production, outages, forecasts and
   forecast emails in one transaction using `_delete_plant_records`, while preserving the
   plant, facts, EIC and maker connections, users, history and shared weather.

## Must hold

- **EIC reconnection and consent across trash:** the deletion record pins any interrupted
  proposal and valid confirmation (operator checks alone supply neither). Operator stops and
  voluntary removals survive restore. On restore, an interrupted proposal takes precedence
  over pending reconnection, but confirmation carries over only if code, known IDs and
  registered name still match ([epias-collection.md](epias-collection.md)). Automatic
  reconnection awaits operator verification of both IDs in the console
  ([platform-console.md](platform-console.md)); changed, missing or ambiguous evidence ends
  consent.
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
