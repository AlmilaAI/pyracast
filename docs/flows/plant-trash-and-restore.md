# Recycle bin

Deleting, restoring and purging a plant with its location (`src/pyracast/trash.py`).

- Deleting stops collection, weather loads, calibration, forecast email and the meter feed in one transaction,
  retiring any open code proposal. Enabled meters keep their codes reserved. Operator holds and voluntary
  removals retain their restrictions and never reconnect on restore.
  An email whose transmission may have begun stays uncertain and keeps its lease, so a late outcome lands.
- Restore works until the purge date, the end of `pyracast.trash.RETENTION`, and while no other plant of the
  workspace holds the location. Lifting a database restore's hold moves a purge date due within a week to a
  week later and sends the warning again ([backups](host-supervision-and-alerting.md#backups)). It revives no stale work: email restarts from the restore, the Solcast site is validated again,
  and a reserved code is proposed again. Only the first lookup can carry the earlier acceptance, and only
  from the connected proposal for that plant and reserved revision. Its code, real-time ID, registered
  name and known settlement IDs must agree with the match. Earlier connected rows supply their recorded
  identity directly. Newer rows must also agree with the frozen offer and acceptance. Restore keeps the
  person, origin and time without creating a replay receipt. A later match requires fresh confirmation
  ([epias-collection](epias-collection.md)).
- A restored reservation stays private and inactive during revalidation and corrections. Trying another
  code keeps the reservation until activation, withdrawal of the open proposal, or purge.
- The purge starts at the instant restore refuses; once it has started, restore stays refused. A warning to
  the administrators goes ahead of it (`src/pyracast/purge_warning.py`); the purge never waits for it.
- The purge deletes children before parents without Django cascades; a forgotten child fails at commit on a
  deferred foreign key ([ARCHITECTURE](../ARCHITECTURE.md#database)). Each cycle's work is bounded, and a cut
  purge resumes first in the next cycle.
- Solcast accounts and request attempts survive the purge, so used quota is never refunded.
