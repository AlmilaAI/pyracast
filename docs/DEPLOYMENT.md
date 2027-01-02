# Production deployment

One Compute Engine VM runs Docker Compose behind Cloudflare. The persistent disk holds PostgreSQL, RabbitMQ and gateway certificates (three daily snapshots). Private hourly and pre-release dumps retain seven days of generations, each UTC day's first hourly dump 30 days under `daily/`. No point-in-time recovery or failover. Migrations close the app. Gateway restarts can interrupt public pages too.

See `deploy/` for host scripts and `infra/terraform/` for infrastructure. [Alerts](#alert-events) · [Restore](#restore-a-backup) · [Failed maintenance](#a-release-that-fails-during-maintenance).

**Shorthand** (run as root in `/opt/pyracast/current`): `compose` = `docker compose --env-file deploy/release.env -f deploy/compose.yaml`; `pyracast` = `compose exec api pyracast`; `bash deploy/one-off.sh pyracast replay_forecast_method` (with its required flags, `--help`) runs a one-off ignored by the watchdog and waited on by releases.

## First setup

Prerequisites: billed GCP project with budget alert, editable DNS domain, Workspace Gmail or SMTP (SPF/DKIM/DMARC), GitHub repo admin. Run Terraform from Cloud Shell at `infra/terraform/versions.tf`'s version (never a service-account JSON key).

### 1. Create the infrastructure

Copy `infra/terraform/terraform.tfvars.example` to `infra/terraform/terraform.tfvars`; set `project_id`, `domain`, `acme_email` (also alert recipient) and `operator_members`. Forks must set `github_repository`, `github_repository_id` and `github_owner_id` before first apply. `secret_replica_location` is immutable.

```bash
export PROJECT_ID=your-project-id
export STATE_BUCKET="pyracast-tfstate-$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)')"
gcloud storage buckets create "gs://$STATE_BUCKET" \
  --project="$PROJECT_ID" --location=europe-west1 --uniform-bucket-level-access --public-access-prevention
gcloud storage buckets update "gs://$STATE_BUCKET" --project="$PROJECT_ID" --versioning
terraform -chdir=infra/terraform init \
  -backend-config="bucket=$STATE_BUCKET" -backend-config=prefix=production
terraform -chdir=infra/terraform plan -out=production.tfplan
terraform -chdir=infra/terraform apply production.tfplan
```

In Cloudflare: add an A record to `instance_ip` (**DNS only** until the first release passes local HTTPS, then **Proxied** with **SSL/TLS Full (strict)** — before proxying, `PYRACAST_PUBLIC_ORIGIN` causes the final `https://DOMAIN` probe to fail since port 443 admits only Cloudflare; unset warns and exits 0). Add no AAAA record (IPv4-only VM); set TLS >=1.2, 0-RTT off, HTTP/2 to origin on, edge HTTPS redirects off (ACME HTTP-01 needs port 80), Remove visitor IP headers and Pseudo IPv4 off (`X-Forwarded-For` identifies visitors), and no Worker/cache rule on sign-in, API or console ([edge-gateway-and-tls](flows/edge-gateway-and-tls.md)).

Releases never run Terraform. After Terraform changes startup inputs, run `sudo google_metadata_script_runner startup` over IAP SSH. Machine changes reboot the VM; after changing machine, memory limits or start order, observe one cold start.

### 2. Add secrets

On a workstation with native Python 3.15.2 and uv and signed-in `gcloud`, `deploy/host_secrets.py` writes `secrets/` without printing values (`PYRACAST_OPENMETEO_API_KEY` is optional, needed only with the paid road enabled). For Gmail (skip for SMTP): enable Gmail API (**Internal** audience, `gmail.send` scope only to avoid 7-day External test token expiry — [Google](https://developers.google.com/identity/protocols/oauth2#expiration)) and save a **Desktop app** client as `secrets/gmail-client.json`. Upload only after every local check succeeds:

```bash
uv run --locked python deploy/host_secrets.py create
# Optional (paid road): uv run --locked python deploy/host_secrets.py set PYRACAST_OPENMETEO_API_KEY
uv run --locked python deploy/host_secrets.py check
uv run --locked python deploy/authorize_gmail.py --sender SENDER
uv run --locked python deploy/host_secrets.py check
gcloud secrets versions add pyracast-runtime --project="$PROJECT_ID" --data-file=secrets/runtime.json
gcloud secrets versions add pyracast-migration --project="$PROJECT_ID" --data-file=secrets/migration.json
gcloud secrets versions add pyracast-database --project="$PROJECT_ID" --data-file=secrets/database.json
```

The VM reads pinned secret versions, never `latest`. Store an off-backup copy of the encryption key, then delete `secrets/`. Allowed prefixes: [ARCHITECTURE](ARCHITECTURE.md#external-providers).

### 3. Enable delivery and create the administrator

- **Optional OAuth**: **Web** clients with callback `https://DOMAIN/api/accounts/{google,microsoft}/login/callback/` (Google: External published, `openid` + `email`; Microsoft: org + personal, delegated `User.Read`, no implicit grant). Store both id and secret or neither (one alone blocks startup).
- **GitHub & first release**: create `production` environment restricted to `main`, protect `main` ([landing rule](flows/developer-quality-gate.md#landing-a-pull-request)), set environment variables from `terraform -chdir=infra/terraform output -json github_environment_variables`, and set repository variable `GCP_DEPLOY_ENABLED=true`. Run **Actions → CI → Run workflow → main**, then **Actions → Release → Run workflow → main** (later landings auto-deploy). The installer runs in `pyracast-release-<sha>-<run>-<attempt>-<try>.service` (survives job cancellation; watch with `journalctl -u`).
- **Mail & admin**: verify mail first via `pyracast check_mail --send-to ADDRESS`. Exit 4 means Gmail grant revoked: fetch `secrets/runtime.json` ([Key rotation](#key-rotation)), place `secrets/gmail-client.json`, run `uv run --locked python deploy/authorize_gmail.py --sender SENDER --replace` and release as a runtime change. Then run `pyracast bootstrap_admin --email ADDRESS`, sign in and enroll a passkey ([platform-admin-access](flows/platform-admin-access.md)). Lost/stolen MFA: `pyracast reset_mfa --email ADDRESS --reason lost_device` (or `compromised`; both accept `--dry-run`), then rerun `bootstrap_admin`.

## Operations and recovery

- Never run `compose config` without `--quiet` or dump container env (contains secrets).
- `/health/ready/` checks API + PostgreSQL only; check background work with `pyracast check_delivery_health`.
- Before Docker restart, reboot or VM stop: `sudo systemctl stop pyracast` and wait.
- `/var/lib/pyracast/release-blocked` blocks `pyracast.service` across reboots; remove only per [failed maintenance](#a-release-that-fails-during-maintenance).
- Releases, backups, watchdog heals, DB resets, recovery and `pyracast.service` stop share `/var/lib/pyracast/release.lock`.
- Manual app stop order: `dispatcher`, `worker`, `background`, `links`, `notifications`, `web`, `api` (leave `postgres`, `rabbitmq`, `gateway`, `maintenance` up).
- Redeploy `main`: **Actions → Release → Run workflow → main** (CI first for expired images). Exit 3 → [failed maintenance](#a-release-that-fails-during-maintenance).
- Never run `migrate --fake` or automatic reverse migrations; never delete or prune a data volume (`postgres` and `rabbitmq` use persistent disk directories).
- Use a reviewed revert on `main` matching the serving schema. Never revert [stopped plant delivery](flows/forecast-email.md#settings) (older code mails again). Before reverting, drain and remove containers dropped from Compose (including `links`).
- Account erasure is irreversible: `pyracast erase_account --account ID` (dry run) -> `systemctl start pyracast-backup.service` (verify upload) -> rerun with `--execute`.
- Never mount a Debian PostgreSQL data dir into PostgreSQL 19.0 on Alpine (dump/restore instead). Installer refuses a new PostgreSQL major: plan and rehearse migration first.
- Authenticated Origin Pulls: verify `curl https://DOMAIN/health/live/` returns `ok` via Cloudflare, enable zone-level origin-pull cert in Cloudflare, set `origin_pull_ca` PEM in Terraform, apply, rerun startup script and release (set `""` to revert).
- CI does not test IAM, bucket, DNS, ACME, Cloud Logging, live mail or providers: after setup test signup, sign-in, one plant and a test alert. Never apply `deploy/compose.smoke.yaml` in production.

### Key rotation

On the workstation, create `secrets/` and fetch Terraform's pinned secret version into it (`pyracast-migration` -> `secrets/migration.json` for `owner-password`); never rerun `create` (replaces encryption key). `TARGET`: `secret-key`, `runtime-password` or `owner-password`.

```bash
gcloud secrets versions access VERSION --secret=pyracast-runtime --project="$PROJECT_ID" \
  --out-file=secrets/runtime.json
uv run --locked python deploy/host_secrets.py rotate TARGET
```

- **Runtime change** (`rotate`, `set`, `unset`, `drop-fallbacks`): upload `pyracast-runtime`, update `runtime_secret_version`, apply Terraform, rerun startup script and redeploy `main` immediately (a service restart before release reads the unapplied password). Run `unset KEY` only once no live release reads it.
- **`owner-password`**: upload `pyracast-migration`, update `migration_secret_version` and `GCP_MIGRATION_SECRET_VERSION`, apply, redeploy.
- **`secret-key`**: keeps the old key as fallback. Retire old writers. Run `pyracast reencrypt_secrets --verify` (includes queued codes and ends pending authenticator sign-ins). Once `pyracast check_secrets --require-primary` exits 0, run `systemctl start pyracast-backup.service`, then release `drop-fallbacks`.
- Delete `secrets/` after any rotation. `rotate` refuses database and broker passwords (init-only on blank volumes).

### Alert events

Test alert: `sudo python3 /opt/pyracast/current/deploy/operations_events.py --test-alert EVENT` (marked `test`).

| Event | Means | Check first | Recover |
| --- | --- | --- | --- |
| `pyracast_watchdog_heartbeat` | Watchdog run ended; absence alerts | `systemctl status pyracast-watchdog.timer`, `journalctl -u pyracast-watchdog.service` | Start timer or stopped VM |
| `pyracast_watchdog_step_failed` | Watchdog `step` timed out or raised | Other lines from that run | Run check manually |
| `pyracast_host_capacity` | Disk or memory below floor (`deploy/watchdog.py`) | `df -h / /var/lib/pyracast`, `free -m` | Free/grow disk; inspect memory |
| `pyracast_reboot_required` | Host needed reboot >7 days | `cat /var/run/reboot-required.pkgs`, `uname -r` | `sudo systemctl stop pyracast && sudo reboot` |
| `pyracast_runtime_unhealthy` | `heal` explains unhealthy `services`: `failed`, `cap_reached` (three heals/hour), `not_restarted` (`reason`; `mail_transmitting`: mail in flight too long); or `pyracast.service` down outside release/stop (`retries`) | `compose ps`, `compose logs --tail 100 SERVICE`, `systemctl status pyracast.service`; stuck actor: `docker inspect --format '{{json .State.Health.Log}}' CONTAINER`; mail: `pyracast transmitting_mail` | Fix cause; `systemctl restart pyracast`. `mail_transmitting`: wait while relay logs progress; if stalled or `uncertain` is acceptable, `[ ! -e /var/lib/pyracast/release-blocked ] && systemctl is-active pyracast && flock -n /var/lib/pyracast/release.lock compose restart notifications` |
| `pyracast_runtime_restarted` | `services` healed from `states`; three runs within an hour alert, a test line never counts | `docker inspect --format '{{.State.ExitCode}} {{.State.OOMKilled}} {{.State.FinishedAt}}' CONTAINER`; memory: `free -m`; preceding release | Fix exit cause or revert release |
| `pyracast_container_restarted` | Docker restarted `container` (`restarts`, `restart_count`, `oom_killed`, `exit_code`) | `compose logs --tail 100 CONTAINER`, `free -m` | Fix crash/OOM |
| `pyracast_delivery_unreadable` | No delivery report (`reason`); 4 in 25 min alert, never tests | `compose ps`, `pyracast check_delivery_health` | Fix reported error |
| `pyracast_fault_began` | [Faults](flows/fault-mails.md) persist/return, or mail failed | Console overview | Follow console advice |
| `pyracast_fault_ended` | Faults cleared | None | None |
| `pyracast_release_blocked` | Maintenance marker stood for `hours` (at 0, verify file); `recovery` names state | `journalctl -u pyracast-release-recovery.service`, release or reset log | Follow state under [Host recovery states](#host-recovery-states) |
| `pyracast_release_recovered` | Host finished interrupted maintenance; `recovery` is `database_unchanged`, `promoted` or `unit_start_unfinished` | `journalctl -u pyracast-release-recovery.service` | Redeploy `main` unless `promoted` |
| `pyracast_certificate_expiring` | Origin cert renewal failing | Gateway logs, port 80 reachability | Fix ACME HTTP-01; gateway auto-renews |
| `pyracast_origin_pull_unenforced` | Origin pull required, but port 443 did not refuse a handshake without edge cert (`observation` names what happened) | Gateway logs, `python3 /opt/pyracast/current/deploy/probe_origin_pull.py DOMAIN` | Redeploy `main`; check `origin_pull_ca` |
| `pyracast_backup_succeeded` | Dump uploaded | None | None |
| `pyracast_backup_skipped` | Release lock held or marker present (`reason`) | Active release or reset | None; next hour backs up |
| `pyracast_backup_failed` | Failed, >90 min old (including maintenance), `pending_upload`, `offsite_overdue` or [frozen](#a-release-that-fails-during-maintenance) | `journalctl -u pyracast-backup.service`, bucket, [offsite](#offsite-rehearsal) | Keep `/var/lib/pyracast/reset/*-pending-*.dump` for retry. Fix cause, run `systemctl start pyracast-backup.service` |
| `pyracast_backup_setting_invalid` | `daily_backups` in `/etc/pyracast/host.json` not boolean | File + `backup_daily_tier` in Terraform | Rerun startup script |
| `pyracast_backup_daily_copied` | First daily dump copied to `daily/` | None | None |
| `pyracast_backup_daily_copy_failed` | Hourly dump succeeded, `daily/` copy failed | Bucket and IAM | Next hourly run retries same UTC day |
| `pyracast_content_sync_unhealthy` | Content timer inactive or no guide check in 10 min (`reason`) | `journalctl -u pyracast-content.service` | `systemctl enable --now pyracast-content.timer` |
| `pyracast_rehearsal_passed` | Restore rehearsal passed, with dump size, dump seconds, and live and restored top-ten table sizes | None | None |
| `pyracast_rehearsal_failed` | Rehearsal failed in `step`; `pyracast_rehearsal_unhealthy` follows | `journalctl -u pyracast-rehearsal.service` | Fix step; `systemctl start pyracast-rehearsal.service` |
| `pyracast_rehearsal_unhealthy` | Last rehearsal failed or stale (for `step=offsite` see [offsite](#offsite-rehearsal)) | `/var/lib/pyracast/last-rehearsal.json` | Same as `pyracast_rehearsal_failed` |
| `pyracast_secrets_failed` | Env-file staging failed (`category`, `secret`) | Release log, `journalctl -u pyracast.service`, reset log | Fix named secret; rerun |

### Other alerts

**Project access changed**: expected during reviewed Terraform apply; otherwise inspect Admin Activity audit log, undo the change and revoke the permission used.
**Container log heartbeat missing**: no `dispatcher` phase-finished heartbeat for 30 min (expected during restore hold or long release); check `compose ps`, `dispatcher` INFO logs and Docker logs.

### Offsite rehearsal

Run `uv run --locked python -m scripts.enable_offsite PROJECT ZONE VM` from a dedicated full main checkout in `~/.local/share/pyracast-offsite` with cf, gcloud, age, Docker and user systemd.
Use a cf profile with access to exactly one account. The script creates the private bucket `pyracast-nightly`.
The private `/var/lib/pyracast/offsite-store.json` enables [nightly copies](flows/host-supervision-and-alerting.md#backups).
Protect the workstation's `~/.config/pyracast-offsite` directory independently. Its identity decrypts the full runtime settings.

Run `systemctl --user start pyracast-offsite.service` after key changes.
Check `journalctl --user -u pyracast-offsite.service`. The monthly drill requires a recent snapshot, rebuilds five images from its commit and tests decryption, grants, counts, mail hold and a plant plan in isolation.
Fence the old host before recovery and reconcile as in step 4 below.

## Restore a backup

1. Pick an archive taken since `/opt/pyracast/current` began serving (`restore` refuses incompatible dumps before touching DB). Copy any `daily/` object or older generation (`gcloud storage ls --all-versions gs://BUCKET/OBJECT`) to a new `postgres/*.dump` object. To upgrade an older dump: apply `deploy/bootstrap.sql` on a throwaway deployed-image PostgreSQL, restore with owners, run current `migrate` as `pyracast_owner` (dumps older than 2026-12-25 22:51 UTC first need `migrate` of `234f3f35`, then `3140a864a`), and upload a custom-format dump.
2. While serving, run `prepare` below (during failed-release maintenance, follow [failed maintenance](#a-release-that-fails-during-maintenance); if down outside maintenance, create empty `/var/lib/pyracast/release-blocked` and stop app containers).
3. Run `restore --confirm OBJECT` and start no release until finished (interrupted -> [failed maintenance](#a-release-that-fails-during-maintenance)).
4. Everyone must sign in again. Unless the helper proves nothing served since the dump, restore holds mail/scheduled work, revokes all portfolio feed tokens and re-enables stopped plants ([what waits](flows/host-supervision-and-alerting.md#backups)). Reconcile members, recipients, invitations, stopped plants and feed tokens immediately, then run `pyracast lift_restore_hold --username ADMIN --dry-run` and execute with the printed `--recovery ID --suppress-through CUTOFF`.

## Database reset and restore

Run `python3 /opt/pyracast/current/deploy/reset_database.py /etc/pyracast/host.json SUBCOMMAND` as root in `tmux`. `reset` requires a verified `prepare` on this host; exit 2 means refused with no data changed (a `restore` refused after claim keeps maintenance active: fix and rerun). All except `abort` refuse while a one-off runs; all except `prepare` refuse while another broker image may have opened broker data. `reset` and `restore` purge all queues. `prepare` -> `abort` tests the tool with brief downtime.

1. `prepare` stops the site with a verified archive (record object + SHA-256). Stop/recover an interrupted `prepare` with `abort`; rerun an interrupted `reset`.
2. Copy archive off-host and verify SHA-256 (authenticator secrets decrypt only with the printed runtime secret version).
3. Run `reset --confirm OBJECT` using step 1's archive (refuses others and interrupted restores), then redeploy `main` (also after exit 3; failures -> [failed maintenance](#a-release-that-fails-during-maintenance)).
4. Create the administrator.
5. After verifying the off-host copy, delete only the step-1 archive and its `.json` from `/var/lib/pyracast/reset` (never the whole directory: it holds active maintenance state).

### A release that fails during maintenance

If refused before maintenance or resumed, fix and redeploy. Otherwise check [Host recovery states](#host-recovery-states), including exit 3.

While `/var/lib/pyracast/frozen.json` exists, preserve markers and databases. Check `journalctl -u pyracast-release-recovery.service`. After `attempts_spent`, repair and reboot. Promotion ends automatic rollback. Restoring loses subsequent writes.

With `frozen-backup.json`, a forward release can repair failed workers. Check `journalctl -u pyracast-frozen.service` for backup failures or delays over 30 minutes. Preserve the helper and database through verification. For `unregistered_database`, follow [orphan recovery](flows/release-pipeline.md#orphan-recovery).

1. **Quiesce** PRs. Cancel queued/running releases and await termination. Run `systemctl stop pyracast-release-recovery.timer` and wait until both `systemctl list-jobs 'pyracast-release-[0-9a-f]*.service' pyracast-release-recovery.service` and `systemctl list-units --state=activating,active,deactivating 'pyracast-release-[0-9a-f]*.service' pyracast-release-recovery.service` return empty. Act alone, start no release, and run `systemctl start pyracast-release-recovery.timer` when finished.
2. **Inspect state**:
   - `cat /var/lib/pyracast/release-blocked`: JSON with `revision` = installer; empty or 32 hex = operator; anything else = find writer first.
   - `cat /var/lib/pyracast/reset/session.json`: matches this maintenance if `marker` equals the marker text (`"restoring": true` = `restore` claim, `object` = archive, `release` = old, `target` = next).
   - `readlink -f /opt/pyracast/current`: moved if it no longer ends in `release`.
3. **Without `frozen.json`, take the first match**
   - **Marker gone**: if `pyracast.service` is inactive, run `systemctl reset-failed pyracast.service && systemctl start pyracast.service`; verify `curl -f https://DOMAIN/health/ready/`; end any leftover session via `python3 /opt/pyracast/current/deploy/release_record.py /etc/pyracast/host.json end`.
   - **Restore claim**: if marker stands and `docker ps` shows no app container (`…-run-…` excluded), rerun `restore` under step 4. Otherwise it reached startup: do not replay; `rm -f /var/lib/pyracast/release-blocked`, then take the first branch.
   - **`current` moved to `target`**: host auto-finishes (`promoted`). Under a uuid marker or `attempts_spent`, run `bash /opt/pyracast/current/deploy/install-units.sh install /opt/pyracast/current && rm -f /var/lib/pyracast/release-blocked`, then take the first branch. Otherwise keep marker (default applies).
   - **Operator marker with no release**: continue that operator procedure.
   - **Default (forward release)**: after reboot, first run `python3 /opt/pyracast/current/deploy/runtime_secrets.py /etc/pyracast/host.json`; then dispatch **Actions → Release → Run workflow → main** (after CI on `main` if images expired).
   - **Unmet conditions** require stopping and retaining the marker pending review.
4. **Exception**: run `python3 /opt/pyracast/current/deploy/reset_database.py /etc/pyracast/host.json abort` or `python3 /opt/pyracast/current/deploy/reset_database.py /etc/pyracast/host.json restore --confirm OBJECT` only when **all** hold:
   - Step 3 reached default or a claim for its own `restore`;
   - `docker ps` shows no app or `migrate` container (stop a lone `web` first);
   - Runtime role matches `/etc/pyracast/host.json`:
     `R=$(readlink -f /opt/pyracast/current); python3 $R/deploy/runtime_secrets.py /etc/pyracast/host.json && docker compose --env-file $R/deploy/release.env -f $R/deploy/compose.yaml up -d --no-recreate --wait --wait-timeout 180 postgres && python3 $R/deploy/bootstrap_database.py switch-runtime $R /run/pyracast/releases/${R##*/}`;
   - Recovery's last report is not `unreadable`, and any session matches the marker;
   - Live advice names it: `python3 /opt/pyracast/current/deploy/release_recovery.py /etc/pyracast/host.json advice`;
   - For `restore`: `OBJECT` equals session `object`, accepting loss of queued messages and writes since that dump ([Restore a backup](#restore-a-backup), step 4).

#### Host recovery states

- `database_unchanged`: `current` serves again; redeploy `main`.
- `promoted`: interrupted release serves from `current`; do not redeploy.
- `unit_start_unfinished`: host started `pyracast.service` left unstarted; redeploy `main`.
- `unit_start_failed`: journal only (3 tries/boot; watchdog alerts `pyracast_runtime_unhealthy`); fix `journalctl -u pyracast.service`, take step 3's first branch and redeploy `main`.
- `migration_may_have_started`: session records a DB change may have started; follow procedure above.
- `support_changed`: another broker image may have opened broker data or `current`'s broker container differs/missing; follow procedure above.
- `restart_inputs_unavailable`: staging `current`'s restart inputs failed or its last check refused before stopping anything; fix and host retries.
- `start_failed`: journal only; failed to serve `current` (3 tries per marker/boot/release -> `attempts_spent`).
- `attempts_spent`: retries exhausted this boot; follow procedure above.
- `unreadable`: recovery evidence/record unreadable or unwritable; repair only from verified evidence via procedure above.
- `unrecognized_marker`: marker matches no step-2 format; inspect per step 2.
- `longer_than_a_release`: watchdog alert for marker >30 min old; follow procedure above.
