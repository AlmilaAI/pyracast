# Solcast archive

Platform administrators import Solcast history, rescale it after a capacity change and restore it after a
database reset; `src/pyracast/forecasts/` does all three.

- The console page and `import_historical_reference` share one importer. An import needs a current, validated
  site with verified capacity semantics and an AC power basis; the gates are checked again at commit, and a
  plant changed since the console preview is refused. A repeated file returns the first import.
- The importer refuses files over its size and row limits and intervals before Solcast's archive start
  (`src/pyracast/forecasts/historical_upload.py`).
- `normalize_reference_capacity` copies a site's collected snapshots to a site that differs only in capacity,
  scaling power by the capacity ratio; originals stay, copies are never rescaled. Run it with `--dry-run`
  first.
- Estimated-actuals requests reach back at most seven days (`src/pyracast/providers.py`), so after a reset
  `restore_provider_snapshots` restores collected history from the reset export
  ([DEPLOYMENT.md](../DEPLOYMENT.md#database-reset-and-restore)); run it with `--dry-run` first.
- Restore takes only live collections and refuses any from the site's approval collection on, so the site's
  schedule is unchanged. Imports and scaled copies are skipped: import the file again and rerun the rescale.
