# Publishing guides and rules

This document describes the content delivery road: packaging verified content bundles from the protected `content` branch and synchronizing them onto the host's `/var/lib/pyracast/content` directory, mounted read-only into `web` at `/content`.

## Delivery pipeline

- `.github/workflows/content.yml` runs on pull requests, pushes and manual dispatches on `content`. It checks out the commit running in production (from GitHub `production` deployments), rejects changes outside `content/` or a committed `content/bundle.json`, validates and compiles the bundle, and passes the compiled package artifact to `publish`.
- `publish` runs `scripts/publish_content.py` using the workflow's `github.run_number` as the package sequence number (never `live + 1`). A second attempt of the same run replaces its own `content-<seq>` tarball (`--clobber`), writes the `content-live` `manifest.json` pointer with retries, and heals a missing pointer on the next run (including manual `workflow_dispatch`).
- App releases perform no network download for content: `deploy/install-release.sh` only ensures `/var/lib/pyracast/content` exists and installs `pyracast-content.service` and `pyracast-content.timer` alongside the other systemd units.

## Host sync, rollback and watchdog

- Every minute `deploy/systemd/pyracast-content.timer` runs `deploy/content_sync.py sync`, which fetches `manifest.json` of the `content-live` release, verifies archive size, SHA-256, safe tar paths, `schemaVersion` and withdrawals, unpacks beside earlier releases, flips `current` atomically, and notifies IndexNow of changed URLs.
- The served release folder is never deleted: if `current` already points to `releases/<seq>`, sync only writes `state.json`.
- `state.json` records `last_succeeded` only when a run reaches that manifest, understands it and succeeds. `deploy/watchdog.py` emits `pyracast_content_sync_unhealthy` if `pyracast-content.timer` is inactive or `last_succeeded` is older than 10 minutes.
- **Immediate host rollback:** on the VM as root, run `python3 /opt/pyracast/current/deploy/content_sync.py rollback` (or pass a sequence number). The timer remembers the rejected high-water sequence and will not flip back until a newer merge publishes.

## First day

1. Land and deploy this delivery road so `/var/lib/pyracast/content` is mounted and `pyracast-content.timer` is active while the site keeps serving built-in pages.
2. From a checkout containing `content/` and the content compiler, run `bash scripts/setup-content-branch.sh` to create and protect `content` and publish initial `content-1` + `content-live`. Wait for `pyracast-content.timer` (about one minute) to populate `/var/lib/pyracast/content/current/bundle.json`.
3. Land the site change that reads `/content` from disk once `/var/lib/pyracast/content/current/bundle.json` is already present.
