# Recycle bin

Deleting, restoring and purging a plant with its location (`src/pyracast/trash.py`).

- Platform weather and shared meter feeds survive deletion and purge. Deleting stops that plant's
  collection, calibration, forecast email and its own meter subscription in one transaction,
  retiring open code work; when plants of other workspaces hold the same code, the shared meter
  feed goes on for them. The deletion record identifies any interrupted proposal and any confirmation
  still valid for it. An operator check alone supplies neither. Enabled meters stay marked for local reconnection on restore.
  Operator stops and voluntary removals survive restoration.
- Trashing deactivates official unit subscriptions. Suspension and renewed review keep them.
  Purge removes private links, inputs and totals. Shared catalogues, unit editions, incidents and
  collection continue even after the final purge until a platform administrator stops collection.
- Deleting cancels pending review notices. Restoring cancels pending deletion warnings. Mail already in
  transmission stays uncertain and keeps its lease for the original sender's result.
- Deleted plants with the same name are disambiguated by id, and each entry shows until when
  it can be restored. Registration withdraws the offer to start a new plant if another plant
  now occupies that location.
- Restore works until the recorded purge date while no other plant in the workspace holds the
  location. The initial period is 30 days (`pyracast.trash.RETENTION`). Lifting a database restore's
  hold moves a purge date due within a week to a week later and sends the warning again
  ([backups](host-supervision-and-alerting.md#backups)). Restore revives no stale work.
  Email restarts from the restore, the Solcast site is validated again,
  and the interrupted proposal takes precedence over a pending reconnection, even before the first connection.
  Only an uninterrupted first match can carry confirmation ([epias-collection](epias-collection.md)).
  A pending reconnection needs the connected proposal for that plant and revision. An interrupted replacement
  needs its own recorded confirmation. The code, real-time ID, registered name and known settlement IDs
  must agree. Earlier connected rows supply their recorded identity directly. Newer rows must also agree
  with the frozen offer and acceptance. Restore keeps the person, origin and time without creating a
  replay receipt. Carry and activation recheck the root receipt and the plant's recorded interruption;
  superseded legacy roots need reproducible confirmation and persist its receipt digest once reproduced
  under lock while carried descendants stay receipt-free. Missing proof or a later match requires fresh
  confirmation. Rejecting carried consent or a historical chain, or ending a restored lookup without a
  match, clears invalid acceptance and detaches foreign restoration links so they cannot block another
  plant's purge.
- Pending reconnection stays local and inactive during checks and corrections. Trying another code keeps
  it pending until activation, withdrawal of the open proposal or purge. Other plants using the same code
  keep their own connections and history throughout.
- Restore rechecks interrupted codes; changed, missing or ambiguous evidence ends consent across retries
  and restores, and activation needs approval. Restoring a plant marks its code for local reconnection
  while automatic reconnection awaits operator verification of both IDs: confirmation resumes the meter,
  and replacement starts a new period. After workspace code removal, verification closes the hold without
  reconnecting only if current revision evidence matches; otherwise the connection history is incomplete
  and may need a repair before the plant can be reconnected. A new workspace request for that code stays
  and its verified activation closes the hold.
- The purge starts at the instant restore refuses; once it has started, restore stays refused. A warning to
  the administrators goes ahead of it (`src/pyracast/purge_warning.py`); the purge never waits for it.
- The purge deletes children before parents without Django cascades (including `MethodIssueVersion`,
  `MethodIssueRefusal` and `ForecastUpdateState` before `MethodIssue` and `Plant`); a forgotten child fails at commit on a
  deferred foreign key ([ARCHITECTURE](../ARCHITECTURE.md#database)). Each cycle's work is bounded, and a cut
  purge resumes first in the next cycle. Purge scrubs addresses and links from notices while preserving
  transmission outcomes. A live forecast sender defers deletion of its own plant until it finishes or its
  database session ends.
- Solcast accounts and request attempts survive the purge, so used quota is never refunded.
