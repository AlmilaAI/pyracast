# Publishing guides and rules

## Where

- `src/pyracast/market_rules/catalog.py`, `src/pyracast/platform_admin/market_rules.py` —
  console-owned market rate register and append-only decisions.
- `web/src/lib/content/market-file.ts`, `store.ts`, `blocks.ts` — rate-file ownership rules,
  bundle reader and `SCHEMA_VERSION` / `MIN_SCHEMA_VERSION`.
- `scripts/publish_content.py`, `.github/workflows/content.yml` — `content` branch validation
  and package publishing.
- `deploy/content_sync.py`, `deploy/systemd/pyracast-content.timer`, `deploy/watchdog.py` —
  host atomic sync, rollback and freshness watchdog.
- `scripts/setup-content-branch.sh` — run with Bash to bootstrap `content`.

## Market rates

Confirm dated decisions in **Piyasa oranları** by passkey. Source corrections (Gazette, EPDK or EPİAŞ HTTPS links) preserve history and source IDs. Only decisions with no superseded rates qualify.

- The console owns `kupst.*`, `imbalance.*`, `market.priceFloor`, `market.priceCeiling`,
  `market.balancingPriceCeiling`, `yekdem.solarJ` and `balancing.quarterHour`; `web/src/lib/content/market-file.ts` refuses
  them in `content/rules/TR/rules.json`.
- The dispatcher writes `TR.json` after each decision; releases and restores write it before
  opening the site. The web server reads it without the API; content checks and the watcher
  read `https://pyracast.app/market-rules.json`. Missing files, damaged checksums and unreadable known rates suppress outputs.
  Unknown rates or formulas leave other rates usable on rollback.
- Set `PYRACAST_MARKET_RULES_DIR` to override fresh-install rates in local builds and browser tests. Deploy compatible readers before publication. After reversal republish and verify both delivery boundaries. Retain console support for historical codes.

## Public price months

Except during restore holds, the dispatcher reconciles Istanbul months every five
minutes, retrying failures after one. Each atomic file carries its checksum and check
time. A matching `.check` renews freshness. `/market-month/YYYY-MM/` reads only files,
rejecting corruption and checks older than 15 minutes. Retry preserves entries.

Check dispatcher failures and `pyracast report_market_coverage`. Settlement review
requires complete hourly coverage. Release and restore run `pyracast publish_market_rules`
before reopening. Verify `/market-rules.json` against [dated limits](../MARKET.md#what-an-error-costs).

## How it works

1. Authors branch from `content`, edit `content/TR/tr/<slug>.md`, `content/media/<file>`,
   `content/rules/TR/rules.json`, `content/withdrawn.json` or `indexnow-key.txt` (authoring
   reference: `content/README.md`), and never commit the compiled bundle.
2. `.github/workflows/content.yml` checks out the validator commit deployed in production,
   rejects edits outside `content/`, and passes the compiled bundle to `publish`. After deployment
   copy this workflow from `main` via PR to `content`, which runs only that exact version.
3. `scripts/publish_content.py` publishes `content-<run_number>` and updates `manifest.json`
   on the `content-live` release.
4. `deploy/systemd/pyracast-content.timer` runs `deploy/content_sync.py sync` on the host,
   verifying size, SHA-256, archive paths, `schemaVersion` and withdrawals before atomically
   flipping `current` and notifying IndexNow. `deploy/watchdog.py` alerts if the timer stops or
   `last_succeeded` goes stale.

## Must hold

- **Release decoupling:** app releases never download content and never block on `content`.
  New hosts serve `503` (`Retry-After: 60`) for guides until the first sync succeeds.
- **Withdrawn slugs are permanent:** remove the `.md` file and add the slug to
  `content/withdrawn.json`. Both CI and host rollback refuse to resurrect it; the site returns
  `410 Gone` with `noindex`.
- **Rollback:** normally revert via a PR on `content`. For immediate host rollback as root, run
  `python3 /opt/pyracast/current/deploy/content_sync.py rollback` (optional sequence number);
  the timer records the rejected high-water mark and will not flip back until a newer merge.
- **Raising `schemaVersion`:** (1) deploy an app raising `SCHEMA_VERSION` while keeping
  `MIN_SCHEMA_VERSION` at the prior value (dual-read in `blocks.ts` and `content_sync.py`);
  (2) merge to `content` or rerun its last workflow so production emits the new schema;
  (3) optionally raise `MIN_SCHEMA_VERSION` later. Rolling the app back past (1) after (2)
  requires rolling back host content too.

## Check

```bash
npm --prefix web run check:content
npm --prefix web run content:impact -- --source <sourceId>
```
