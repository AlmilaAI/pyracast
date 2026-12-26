# Publishing guides and rules

Guides, pictures and dated market-rule values publish through the protected `content` branch without building images or restarting containers. Changes pass checks in under a minute and appear on the site one to two minutes after merge.

## Files on the `content` branch

| Path | Holds |
| --- | --- |
| `content/TR/tr/<slug>.md` | One Turkish guide per file (schema, tags and placeholders in `content/README.md`) |
| `content/media/<file>` | Guide images (`.webp`, `.png`, `.jpg`, `.svg`, lowercase `[a-z0-9._-]`) |
| `content/rules/TR/rules.json` | Dated legal values, sources, observations and optional `underReview` quarantine |
| `content/withdrawn.json` | Permanently withdrawn slugs (`{"slugs": [...]}`) |
| `content/indexnow-key.txt` | Optional public IndexNow key (8–128 `[A-Za-z0-9-]`), served at `/indexnow-key.txt` |

Never commit `content/bundle.json`. The workflow compiles it at publish time and local tooling builds it on demand.

## Check locally and open a pull request

Create a branch from `content`, edit files under `content/`, and run from the repository root:

```bash
npm --prefix web run check:content
npm --prefix web run content:impact -- --source <sourceId>
```

Fix any gate issue and open a pull request targeting `content`. `.github/workflows/content.yml` checks out the validator commit currently running in production (from GitHub `production` deployments), rejects any change outside `content/`, and hands the compiled bundle to `publish` as an artifact. An app release performs no network download for content and never waits on or fails because of `content`.

After merge (or manual `workflow_dispatch` on `content`), `publish` runs `scripts/publish_content.py` using `github.run_number` as the package sequence number. A second attempt of the same run replaces its own `content-<seq>` tarball, writes `content-live/manifest.json` with retries, and heals a missing pointer on the next run. Every minute `deploy/systemd/pyracast-content.timer` runs `deploy/content_sync.py sync`, which verifies size, SHA-256, safe archive paths, `schemaVersion` and withdrawals, unpacks beside earlier releases, never deletes the currently served folder, flips `current` atomically, and notifies IndexNow of changed URLs. `deploy/watchdog.py` alerts if the timer stops or `last_succeeded` (the last run that reached and understood `content-live/manifest.json`) is older than 10 minutes.

## Going back and withdrawing an article

- **Normal rollback:** open a `git revert` pull request on `content`. Merging publishes a higher sequence number that replaces the mistake within two minutes.
- **Immediate host rollback:** on the VM as root, run `python3 /opt/pyracast/current/deploy/content_sync.py rollback` (or pass a sequence number). The timer remembers the rejected high-water sequence and will not flip back until a newer merge publishes.
- **Withdraw a text:** remove its `.md` file and add its slug to `content/withdrawn.json`. Both CI and host rollback refuse to resurrect a withdrawn slug, and the site answers `410 Gone` with `noindex`.

## First day and raising `schemaVersion`

- **First day (zero 503 gap):** land the content delivery road first (`pr/BLOGA`) so the host mounts `/var/lib/pyracast/content` and runs `pyracast-content.timer` while the site still serves compiled-in pages; then run `bash scripts/setup-content-branch.sh` from a checkout containing `content/` to seed/protect `content` and publish `content-1` + `content-live`; wait ~1–2 minutes until `/var/lib/pyracast/content/current/bundle.json` is on disk; then land the site change (`pr/BLOG`) that reads `/content`. On a brand-new host with an empty disk, guides answer `503` with `Retry-After: 60` until the timer's first sync succeeds.
- **Raising `schemaVersion`:** (1) deploy an app release that raises `SCHEMA_VERSION` while keeping `MIN_SCHEMA_VERSION` at the previous number (dual-read in `web/src/lib/content/blocks.ts` and `deploy/content_sync.py`); (2) merge or dispatch `.github/workflows/content.yml` on `content` so production's validator emits the new schema and the host swaps cleanly; (3) optionally raise `MIN_SCHEMA_VERSION` in a later app release.
