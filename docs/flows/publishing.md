# Publishing guides and rules

Guides, pictures and notice deadlines publish through the protected `content` branch without building images or restarting containers. Changes pass checks in under a minute and appear on the site one to two minutes after merge.

## Market rates

In **Piyasa oranları**, choose **Karar ekle** or **Kesinleştir**. Enter the first Istanbul day, decision, Gazette link and article. Enter only changed values (4,9 means 4.9%). Check the example and any retroactive effect, then confirm with a passkey. **Geçmiş** lets you correct the first day or reverse an entry. Both append decisions. Verify publication time and the affected calculator.

The console owns kupst.*, imbalance.*, market.priceFloor/Ceiling, yekdem.solarJ and balancing.quarterHour. Each dispatcher cycle (30 seconds) replaces TR.json atomically on change. The web server reads it independently of the API. The content check and watcher read [the public register](https://pyracast.app/market-rules.json). Missing or damaged rates suppress results. For local previews set PYRACAST_MARKET_RULES_DIR to the absolute path of `src/pyracast/market_rules/migrations` or a local export.

1. Create the persistent market-rules directory, stop the dispatcher, drain and migrate. The migration seeds the dated decisions once.
2. After grants, run `pyracast publish_market_rules` as the dispatcher before opening web, including on restores. Verify the public revision and calculator with the previous guide bundle. The reader discards embedded rates.
3. Only then remove console rates from the content branch and publish. Resume edits after verification.
4. Roll back guides independently. Keep the register, mount and compatible reader and writer through application rollbacks. For older code, port the fix forward. Reversing a rate belongs in **Geçmiş**.

## Files on the `content` branch

| Path | Holds |
| --- | --- |
| `content/TR/tr/<slug>.md` | One Turkish guide per file (schema, tags and placeholders in `content/README.md`) |
| `content/media/<file>` | Guide images (`.webp`, `.png`, `.jpg`, `.svg`, lowercase `[a-z0-9._-]`) |
| `content/rules/TR/rules.json` | Deadlines, usage limits, sources, observations and optional `underReview` quarantine |
| `content/withdrawn.json` | Permanently withdrawn slugs (`{"slugs": [...]}`) |
| `indexnow-key.txt` in the same folder | Optional public IndexNow key (8–128 `[A-Za-z0-9-]`), served at `/indexnow-key.txt` |

Never commit the compiled bundle: the workflow makes it when it publishes and local tooling builds it on demand.

## Check locally and open a pull request

Create a branch from `content`, edit files under `content/`, and run from the repository root:

```bash
npm --prefix web run check:content
npm --prefix web run content:impact -- --source <sourceId>
```

Fix any gate issue and open a pull request targeting `content`. `.github/workflows/content.yml` checks out the validator commit currently running in production (from GitHub `production` deployments), rejects any change outside `content/`, and hands the compiled bundle to `publish` as an artifact. An app release performs no network download for content and never waits on or fails because of `content`.

After the merge `publish` runs `scripts/publish_content.py` using `github.run_number` as the package sequence number. A second attempt of the same run replaces its own `content-<seq>` tarball, writes `manifest.json` of the `content-live` release with retries, and heals a missing pointer on the next run or when a run is started again. Every minute `deploy/systemd/pyracast-content.timer` runs `deploy/content_sync.py sync`, which verifies size, SHA-256, safe archive paths, `schemaVersion` and withdrawals, unpacks beside earlier releases, never deletes the currently served folder, flips `current` atomically, and notifies IndexNow of changed URLs. `deploy/watchdog.py` alerts if the timer stops or `last_succeeded` (the last run that reached and understood that manifest) is older than 10 minutes.

## Going back and withdrawing an article

- **Normal rollback:** open a `git revert` pull request on `content`. Merging publishes a higher sequence number that replaces the mistake within two minutes.
- **Immediate host rollback:** on the VM as root, run `python3 /opt/pyracast/current/deploy/content_sync.py rollback` (or pass a sequence number). The timer remembers the rejected high-water sequence and will not flip back until a newer merge publishes.
- **Withdraw a text:** remove its `.md` file and add its slug to `content/withdrawn.json`. Both CI and host rollback refuse to resurrect a withdrawn slug, and the site answers `410 Gone` with `noindex`.

## Starting anew and raising `schemaVersion`

- **A repository without the branch:** run `bash scripts/setup-content-branch.sh` from a checkout that holds `content/`. It seeds and protects the branch and publishes the first package.
- **A new host:** guides answer `503` with `Retry-After: 60` until the timer's first sync, one to two minutes after the first release.
- **Raising `schemaVersion`:** (1) deploy an app release that raises `SCHEMA_VERSION` while keeping `MIN_SCHEMA_VERSION` at the previous number (dual-read in `web/src/lib/content/blocks.ts` and `deploy/content_sync.py`); (2) merge a change to `content`, or start its last run again, so production's validator emits the new schema and the host swaps cleanly; (3) optionally raise `MIN_SCHEMA_VERSION` in a later app release. Rolling the app back past step (1) after step (2) also needs the host content rollback above: the older app cannot read the newer package.
