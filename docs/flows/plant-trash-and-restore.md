# Recycle bin

Deleting, restoring and purging a plant with its location (`src/pyracast/trash.py`).

- Deleting stops collection, weather loads, calibration, forecast email and the meter feed in one transaction,
  retiring any open code proposal and releasing the held or enabled EIC code (recording the bin release).
  An email whose transmission may have begun stays uncertain and keeps its lease, so a late outcome lands.
- Restore works until the purge date, the end of `pyracast.trash.RETENTION`, and while no other plant of the
  workspace holds the location. Lifting a database restore's hold moves a purge date due within a week to a
  week later and sends the warning again ([backups](host-supervision-and-alerting.md#backups)). It revives no stale work: email restarts from the restore, the Solcast site is validated again,
  and a code released by the bin is proposed again — reconnecting automatically only when the lookup returns the
  exact identity a person had accepted before ([epias-collection](epias-collection.md)).
- The purge starts at the instant restore refuses; once it has started, restore stays refused. A warning to
  the administrators goes ahead of it (`src/pyracast/purge_warning.py`); the purge never waits for it.
- The purge deletes children before parents without Django cascades; a forgotten child fails at commit on a
  deferred foreign key ([ARCHITECTURE](../ARCHITECTURE.md#database)). Each cycle's work is bounded, and a cut
  purge resumes first in the next cycle.
- Solcast accounts and request attempts survive the purge, so used quota is never refunded.
