# Production deployment

One Compute Engine VM runs every service under Docker Compose behind Cloudflare; PostgreSQL, RabbitMQ and the
gateway's certificates live on a persistent data disk. Hourly and pre-release dumps go to a private bucket
that deletes each generation seven days after creation; the first of each UTC day stays 30 days under
`daily/`, and the data disk is snapshotted daily for three days. There is no
point-in-time recovery and no failover. A release may run at any time; it closes the site while it migrates,
otherwise for seconds. On the VM, `compose` stands for
`docker compose --env-file deploy/release.env -f deploy/compose.yaml`,
typed in full as root in `/opt/pyracast/current`; `pyracast` commands run in `api` (`compose exec api pyracast`;
`bash deploy/one-off.sh pyracast replay_forecast_method` runs a one-off the watchdog ignores and releases
wait for).

## First setup

You need a billed Google Cloud project with a budget alert, a domain whose DNS you edit, a Workspace Gmail
sender or SMTP with SPF, DKIM and DMARC, and administration of the GitHub repository. Run Terraform from Cloud
Shell at the version `infra/terraform/versions.tf` requires, never with a service-account JSON key.

### 1. Create the infrastructure

The state bucket is private, versioned and apart from the application, so a destroy cannot remove it. Copy
`infra/terraform/terraform.tfvars.example` to `infra/terraform/terraform.tfvars`; set `project_id`, `domain`,
`acme_email` (also the alert address) and `operator_members`. A fork sets `github_repository`,
`github_repository_id` and `github_owner_id` before the first apply: the defaults give this repository the
deployment rights. `secret_replica_location` cannot change: a moved deployment keeps it.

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

In Cloudflare, point an A record at the `instance_ip` output, **DNS only** until the first release passes its
local HTTPS check, then **Proxied** with **SSL/TLS Full (strict)**; until then, with `PYRACAST_PUBLIC_ORIGIN`
set, that Release's final probe of `https://DOMAIN` fails (port 443 admits only Cloudflare); unset, it warns
and exits 0 without probing. Add no AAAA record (the VM is
IPv4-only); set the zone's minimum TLS version to 1.2, 0-RTT off and HTTP/2 to origin on; keep edge HTTPS
redirects off (ACME HTTP-01 needs port 80), and the managed transform Remove visitor IP headers and Pseudo IPv4 off (the application reads the visitor from the `X-Forwarded-For`
Cloudflare appends); add no Worker, proxy or cache rule for sign-in, API or console answers
([edge-gateway-and-tls](flows/edge-gateway-and-tls.md)). The startup script runs at every boot; after an apply
that changes its input, run `sudo google_metadata_script_runner startup` over IAP SSH. An apply that changes
the machine restarts the VM. Releases never apply Terraform: apply a change under `infra/terraform/` yourself.

### 2. Add secrets

On a workstation with native Python 3.15.2 and uv and a signed-in Google Cloud CLI, `deploy/host_secrets.py`
writes secret files into `secrets/` without printing values; `PYRACAST_OPENMETEO_API_KEY` is optional
(needed only with the paid road on). For Gmail, enable the Gmail API (**Internal** audience, only `gmail.send`
scope) to avoid seven-day refresh tokens of an External app in testing
([Google](https://developers.google.com/identity/protocols/oauth2#expiration)). Save a **Desktop app** client
as `secrets/gmail-client.json`; the Gmail helper (skip it for SMTP) stores the token once its check mail is
accepted. Upload only once every earlier command succeeded.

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

Terraform creates the secrets empty and pins version numbers; the VM never reads `latest`. Keep a copy of the
encryption key apart from the backups, then delete `secrets/`. Key names follow
[ARCHITECTURE](ARCHITECTURE.md#external-providers).

### 3. Enable delivery and create the administrator

Google and Microsoft sign-in are optional, each a **Web** OAuth client with the redirect URI
`https://DOMAIN/api/accounts/{google,microsoft}/login/callback/`: Google External and published, scopes
`openid` and `email`; Microsoft for organizational and personal accounts, delegated `User.Read`, no implicit
grant. Store a client's id and secret together or neither: one alone stops the application at start.

In GitHub, create the environment `production` limited to `main`, protect `main` by the
[landing rule](flows/developer-quality-gate.md#landing-a-pull-request), add the values of
`terraform -chdir=infra/terraform output -json github_environment_variables` as environment variables, and
`GCP_DEPLOY_ENABLED=true` as a **repository** variable (the authorization job runs outside the environment).
Run **Actions → CI → Run workflow → main**: its Release installs, as after every later CI run on
`main`. The installer runs in the transient unit `pyracast-release-<sha>-<run>-<attempt>-<try>.service`, so a
cancelled job does not stop it: follow it with `journalctl -u`. Verify mail first: the first sign-in mails a code. Run
`pyracast bootstrap_admin --email ADDRESS`, sign in and add a passkey on the console's Passkeys page
([platform-admin-access](flows/platform-admin-access.md)). If it is lost,
`pyracast reset_mfa --email ADDRESS --reason lost_device` (`--reason compromised` for a stolen one) removes
every second factor of the account and ends all its sessions; then run `bootstrap_admin` again. Both take
`--dry-run`. `pyracast check_mail --send-to ADDRESS` sends a test mail; exit 4 means the Gmail grant was
revoked: fetch `secrets/runtime.json` as under "Key rotation", put the Desktop client in
`secrets/gmail-client.json`, run `uv run --locked python deploy/authorize_gmail.py --sender SENDER --replace`
and release the file as a runtime change.

## Operations and recovery

- Never run `compose config` without `--quiet` or print a container's environment: they hold secrets.
- `/health/ready/` proves only the API and PostgreSQL; for background work run
  `pyracast check_delivery_health`.
- Before restarting Docker, rebooting or stopping the VM, run `sudo systemctl stop pyracast` and wait.
- `/var/lib/pyracast/release-blocked` blocks `pyracast.service` starts across reboots; remove it only as
  directed under "A release that fails during maintenance".
- Releases, hourly backups, watchdog restarts, database resets, release recovery and stopping
  `pyracast.service` share `/var/lib/pyracast/release.lock`.
- `needrestart` skips Pyracast jobs, which load updated libraries on their next start.
- The application containers are `dispatcher`, `worker`, `background`, `notifications`, `api` and `web`;
  stop them by hand in that order and leave `postgres`, `rabbitmq`, `gateway` and `maintenance` running.
- To redeploy `main`, run **Actions → CI → Run workflow → main**, which rebuilds its images. If a landing
  replaces that run while it waits, follow the newer commit's run. If the Release reports "Superseded" or
  "Nothing to release", run **Actions → Release → Run workflow → main**. On exit 3,
  follow "A release that fails during maintenance"; dispatch only as its branch says.
- Never use `migrate --fake` or automatic reverse migrations; never delete or prune a data volume.
- Rollback is a reviewed revert on `main` whose code fits the current schema; an image tag cannot undo a
  schema. Never revert the [end of a plant's delivery](flows/forecast-email.md#settings) once a plant was
  turned off: the older code mails it again. A revert that takes a service out of the Compose file leaves
  its container running: stop and remove that container by hand.
- Account erasure cannot be undone: run `pyracast erase_account --account ID` (a dry run), take a backup
  (`systemctl start pyracast-backup.service`, check its upload), then add `--execute`.
- Never mount a Debian PostgreSQL data directory into the PostgreSQL 19.0 on Alpine image; dump and restore.
  The installer refuses a new PostgreSQL major: plan, build and rehearse carrying the data over first.
- To require Authenticated Origin Pulls, check that `curl https://DOMAIN/health/live/` from the VM answers
  `ok` through Cloudflare, upload a zone-level origin-pull client certificate and turn the feature on in
  Cloudflare, set `origin_pull_ca` to its CA's PEM, apply, rerun the startup script and release; set it to
  `""` the same way to go back.
- CI does not prove IAM, the bucket, DNS, ACME, Cloud Logging, live mail or providers: after setup, test
  signup, sign-in and one plant on the host, and send a test alert. Never apply `deploy/compose.smoke.yaml`
  here.

### Key rotation

On the workstation, create `secrets/` and fetch into it the version Terraform pins of the secret you change
(`pyracast-migration` into `secrets/migration.json` for `owner-password`); never run `create` again, which
makes a new encryption key. `rotate` changes the local file; `TARGET` is `secret-key`, `runtime-password` or
`owner-password`.

```bash
gcloud secrets versions access VERSION --secret=pyracast-runtime --project="$PROJECT_ID" \
  --out-file=secrets/runtime.json
uv run --locked python deploy/host_secrets.py rotate TARGET
```

A runtime change (also `set`, `unset`, `drop-fallbacks`): upload a new `pyracast-runtime` version, set
`runtime_secret_version`, apply, rerun the startup script and redeploy `main` at once: a start of
`pyracast.service` before that release reads the new version, whose runtime password the database does not
know yet. `owner-password`: upload a new `pyracast-migration` version, set `migration_secret_version` and
`GCP_MIGRATION_SECRET_VERSION`, apply, redeploy. Then delete `secrets/`. A new secret key keeps the old one as
a fallback. After the release that carries it (it restarts every process on the new key), run
`pyracast reencrypt_secrets --verify`, which ends pending sign-ins of accounts with an authenticator; once
`pyracast check_secrets --require-primary` exits 0, run `drop-fallbacks` and release that. Run `unset KEY`
only once no live release reads the key. `rotate` refuses the database and broker passwords: they only
initialize a new data directory.

### Alert events

`sudo python3 /opt/pyracast/current/deploy/operations_events.py --test-alert EVENT` writes a sample marked
`test`.

| Event | Means | Check first | Recover |
| --- | --- | --- | --- |
| `pyracast_watchdog_heartbeat` | One watchdog run ended; its absence alerts | `systemctl status pyracast-watchdog.timer`, `journalctl -u pyracast-watchdog.service` | Start the timer or a stopped VM |
| `pyracast_watchdog_step_failed` | One watchdog check (`step`) timed out or raised | The run's other lines | Run that check by hand |
| `pyracast_host_capacity` | A disk or memory is below its floor (`deploy/watchdog.py`) | `df -h / /var/lib/pyracast`, `free -m` | Free or grow the disk; find what holds memory |
| `pyracast_reboot_required` | The host has needed a reboot for over seven days | `cat /var/run/reboot-required.pkgs`, `uname -r` | `sudo systemctl stop pyracast`, then `sudo reboot` |
| `pyracast_runtime_unhealthy` | `heal` names why `services` stay unhealthy: `failed`, `cap_reached` (three heals an hour), `not_restarted` (`reason`; `mail_transmitting`: mail in flight too long); or `pyracast.service` is down outside a release or stop | `compose ps`, `compose logs --tail 100 SERVICE`, `systemctl status pyracast.service`; stuck actor: `docker inspect --format '{{json .State.Health.Log}}' CONTAINER`; mail: `pyracast transmitting_mail` | Fix the cause; `systemctl restart pyracast`. `mail_transmitting`: wait while relay logs progress; if stalled or `uncertain` is acceptable, `[ ! -e /var/lib/pyracast/release-blocked ] && systemctl is-active pyracast && flock -n /var/lib/pyracast/release.lock compose restart notifications` |
| `pyracast_runtime_restarted` | `services` recovered from `states` after a heal; three such runs within an hour alert, a test line never counts | `docker inspect --format '{{.State.ExitCode}} {{.State.OOMKilled}} {{.State.FinishedAt}}' CONTAINER`; memory: `free -m`; a preceding release | Fix what the exit names; revert a release causing it |
| `pyracast_delivery_unhealthy` | Checks failed for 20 minutes, named in `checks`; `alarms`, `dispatch_phases`, `broker_unreachable`, `missing_queues` and `unconsumed_queues` say where, `outcome: unreadable` that no report named a cause | The console's operations page, `pyracast check_delivery_health` | Follow the console's advice beside each alarm |
| `pyracast_steps_waiting_for_platform_admin` | Plants wait for a step only the platform administrator can take | The console's overview and plant list | Follow each plant's link |
| `pyracast_release_blocked` | The maintenance marker has stood for `hours`, rounded to a tenth (at 0, check the marker exists); `recovery` names the state | `journalctl -u pyracast-release-recovery.service`, the release log or the reset tool's output | The state's line under "Host recovery states" |
| `pyracast_release_recovered` | The host finished an interrupted release's maintenance; `recovery` is `database_unchanged`, `promoted` or `unit_start_unfinished` | `journalctl -u pyracast-release-recovery.service` | Redeploy `main`, unless `promoted` |
| `pyracast_certificate_expiring` | Origin certificate renewal is failing | Gateway logs, port 80 reachability | Fix the ACME challenge; the gateway renews itself |
| `pyracast_origin_pull_unenforced` | Origin pulls are required, but port 443 did not refuse a handshake without the edge certificate; `observation` says what it saw | Gateway logs, `python3 /opt/pyracast/current/deploy/probe_origin_pull.py DOMAIN` | Redeploy `main`; check `origin_pull_ca` |
| `pyracast_backup_succeeded` | A dump was uploaded | None | None |
| `pyracast_backup_skipped` | The release lock stayed held or the maintenance marker exists (`reason`) | Whether a release or the reset tool runs | None; the first hour after it ends backs up |
| `pyracast_backup_failed` | A dump failed, or none verified within 90 minutes of the last or a maintenance's end | `journalctl -u pyracast-backup.service`, the bucket | Fix the cause; `systemctl start pyracast-backup.service` |
| `pyracast_backup_setting_invalid` | `daily_backups` in `/etc/pyracast/host.json` is not a boolean | The file and `backup_daily_tier` in Terraform | Rerun the startup script, which rewrites it |
| `pyracast_backup_daily_copied` | The day's first backup was copied under `daily/` | None | None |
| `pyracast_backup_daily_copy_failed` | The hourly dump succeeded, its daily copy did not | The bucket and its IAM | The next hourly backup retries the same UTC day |
| `pyracast_content_sync_unhealthy` | No check for new guides in ten minutes (`reason`) | `journalctl -u pyracast-content.service` | `systemctl enable --now pyracast-content.timer` |
| `pyracast_rehearsal_passed` | A restore rehearsal passed | None | None |
| `pyracast_rehearsal_failed` | A rehearsal failed in `step`; `pyracast_rehearsal_unhealthy` follows | `journalctl -u pyracast-rehearsal.service` | Fix the step; `systemctl start pyracast-rehearsal.service` |
| `pyracast_rehearsal_unhealthy` | The last rehearsal failed or none passed recently | `/var/lib/pyracast/last-rehearsal.json` | As for `pyracast_rehearsal_failed` |
| `pyracast_secrets_failed` | Preparing environment files failed for a release, service start or the reset tool | The release log, `journalctl -u pyracast.service` or the reset tool's output | Fix what `category` and `secret` name; rerun what failed |

### Other alerts

Every other alert's text says what to check. **Project access changed**: expected during a reviewed Terraform
apply; otherwise read the Admin Activity audit entry, undo the change and revoke the permission used.

### Slow statements and locks

- `slow_statement` lines in an application container's log: a statement of one second or more, without
  its values, with the database `backend` that ran it and, from five seconds, the outline of its plan.
- `still waiting for` lines in the `postgres` log name the `backend` that holds the lock; its own slow
  lines say what it ran. `temporary file` lines report files of 16 MB or more.
- Totals per statement: `pg_stat_statements`, which the application role reads for its own statements.
  No error, lock wait or temporary file line of the server carries a statement's text, which holds its
  values. A broken constraint or a deadlock report can still name values.

## Restore a backup

1. Pick an archive taken since the release in `/opt/pyracast/current` began serving: `restore` refuses one that
   release cannot serve before it changes the database. It reads a live object by name: copy a `daily/`
   object, or an older generation that `gcloud storage ls --all-versions gs://BUCKET/OBJECT` lists, to a new
   `postgres/` name ending in `.dump`. Bring an older archive forward first: apply `deploy/bootstrap.sql` to a
   throwaway PostgreSQL of the deployed image, restore the archive into it with its owners, run the current
   release's `migrate` there as `pyracast_owner` and upload a custom-format dump of the result under such a
   name. Before that, an archive older than 25 December 2026, 22:51 UTC, needs the `migrate` of
   release `234f3f35`, then of `3140a864a`.
2. While the site serves, run `prepare` (below). In the maintenance of a failed release, skip it and run
   `restore` only as "A release that fails during maintenance" says. If the site is down outside a
   maintenance, create an empty `/var/lib/pyracast/release-blocked` and stop the application containers
   instead.
3. Run `restore --confirm OBJECT` and start no release until it ends: its claim holds off releases and the
   host's recovery only while its marker stands. If interrupted: "A release that fails during maintenance".
4. Unless the helper knows that nothing served since the archive was dumped, the restore holds mail and
   scheduled work, ending every session ([what waits](flows/host-supervision-and-alerting.md#backups)).
   At once, bring members, recipients and invitations to the access intended now. Run
   `pyracast lift_restore_hold --username ADMIN --dry-run` (`ADMIN`: the username `bootstrap_admin`
   printed), then replace `--dry-run` with `--recovery ID --suppress-through CUTOFF` as it prints them.

## Database reset and restore

Run `python3 /opt/pyracast/current/deploy/reset_database.py /etc/pyracast/host.json SUBCOMMAND` as root inside
`tmux`. `reset` refuses unless `prepare` verifiably succeeded on this host; both print the next command; exit
2 means refused and no data changed; a `restore` refused after its claim still holds the maintenance: fix the
cause and run it again. All but `abort` refuse while a one-off runs; all but `prepare` refuse while another
broker image may have opened the broker data. `reset` and `restore` purge every queue. `prepare`, then
`abort`, proves the tool on the host with minutes of downtime.

1. `prepare` stops the site with a verified archive; note its object and SHA-256 value.
   To stop here, or after an interrupted `prepare`, run `abort`; an interrupted `reset` is rerun.
2. Copy the object out of the bucket and check its SHA-256; the archive's authenticator secrets decrypt only
   with the printed runtime secret version.
3. `reset --confirm OBJECT` with the step 1 archive (it refuses any other and an interrupted `restore`), then
   redeploy `main` (above), running Release also after exit 3.
4. If that release fails, follow "A release that fails during maintenance".
5. Create the administrator.
6. Once your off-host copy matches, delete the step 1 archive and its `.json` record from
   `/var/lib/pyracast/reset`, which hold every erased row; never the whole directory, which also holds the
   recovery point of an open maintenance.

### A release that fails during maintenance

A release refused before maintenance, or that left the previous release serving, needs a fix and a new
release. Otherwise the site stays down, also after an automatic release held (exit 3): see "Host recovery
states", then:

1. **Quiesce.** Stop enqueueing pull requests; cancel every waiting or running Release run, also of entries
   still landing, and wait until each ends. Run `systemctl stop pyracast-release-recovery.timer` and wait
   until both `systemctl list-jobs 'pyracast-release-[0-9a-f]*.service' pyracast-release-recovery.service` and
   `systemctl list-units --state=activating,active,deactivating 'pyracast-release-[0-9a-f]*.service' pyracast-release-recovery.service`
   list nothing. Act alone, start no release, and at the end run
   `systemctl start pyracast-release-recovery.timer`.
2. **Identify what holds the maintenance** from the marker, its session and the logs: the recovery's journal is
   also silent while another holds the lock.
   - `cat /var/lib/pyracast/release-blocked`: JSON with a `revision` is the installer's marker; empty or 32
     hexadecimal characters an operator's; anything else: find its writer first.
   - `cat /var/lib/pyracast/reset/session.json` belongs to this maintenance if its `marker` is the marker's
     text: `"restoring": true` is a claim by `restore` (also once the marker is gone), `object` its archive,
     `release` the previous release, `target` the next.
   - `readlink -f /opt/pyracast/current`: `current` moved if it no longer ends in that `release`.
3. **Take the first branch that applies.**
   - The marker is gone: unless `pyracast.service` is active, run
     `systemctl reset-failed pyracast.service && systemctl start pyracast.service`; check that
     `curl -f https://DOMAIN/health/ready/` answers, then end a remaining session with
     `python3 /opt/pyracast/current/deploy/release_record.py /etc/pyracast/host.json end`.
   - A claim: while the marker stands and `docker ps` lists no application container (one-offs `…-run-…` do
     not count), run its `restore` again under step 4. Otherwise it reached its start: do
     not replay it; run `rm -f /var/lib/pyracast/release-blocked`, then the first branch.
   - `current` moved to the session's `target`: the host finishes it (`pyracast_release_recovered`:
     `promoted`). Under a uuid marker or after `attempts_spent`, run
     `bash /opt/pyracast/current/deploy/install-units.sh install /opt/pyracast/current && rm -f /var/lib/pyracast/release-blocked`,
     then the first branch. Otherwise keep the marker: the default applies.
   - An operator's marker that no release has run in: continue that procedure.
   - Otherwise, the default, a forward release that applies its migrations (the job retried it once):
     after a reboot first run
     `python3 /opt/pyracast/current/deploy/runtime_secrets.py /etc/pyracast/host.json`; then run
     **Actions → Release → Run workflow → main** or re-run a held Release of `main`'s head, after
     CI on `main` if its images expired.
   - When no branch applies or a condition cannot be met, change nothing more and leave the marker: production
     stays down and intact until the evidence is read.
4. **The exception**: `python3 /opt/pyracast/current/deploy/reset_database.py /etc/pyracast/host.json abort`
   or `python3 /opt/pyracast/current/deploy/reset_database.py /etc/pyracast/host.json restore --confirm OBJECT`
   instead, only when all hold:
   - step 3 found the default, or a claim for its own `restore`;
   - `docker ps` lists no application container and no `migrate` one;
   - the runtime role has the password `/etc/pyracast/host.json` names:
     `R=$(readlink -f /opt/pyracast/current); python3 $R/deploy/runtime_secrets.py /etc/pyracast/host.json && docker compose --env-file $R/deploy/release.env -f $R/deploy/compose.yaml up -d --no-recreate --wait --wait-timeout 180 postgres && python3 $R/deploy/bootstrap_database.py switch-runtime $R /run/pyracast/releases/${R##*/}`;
   - the recovery's last report is not `unreadable`, and a session, if any, is the marker's (step 2);
   - advice read just now names it:
     `python3 /opt/pyracast/current/deploy/release_recovery.py /etc/pyracast/host.json advice`;
   - for `restore`: `OBJECT` is the session's `object`; you give up every queued message and all written
     since that dump ("Restore a backup", step 4).

#### Host recovery states

- `database_unchanged`: the release in `current` serves again; redeploy `main`.
- `promoted`: the interrupted release serves from `current`; release nothing again.
- `unit_start_unfinished`: this run started the `pyracast.service` an earlier try left unstarted; redeploy
  `main`.
- `unit_start_failed`: journal only, three tries per boot; the watchdog alerts `pyracast_runtime_unhealthy`.
  Fix what `journalctl -u pyracast.service` names, then take the procedure's first branch and redeploy `main`.
- `migration_may_have_started`: a session records a database change: the procedure.
- `support_changed`: another broker image may have opened the broker data, or `current`'s broker container
  is missing or differs: the procedure.
- `restart_inputs_unavailable`: before this try stopped anything, staging `current`'s restart inputs failed,
  or its last check refused; fix it, the host retries.
- `start_failed`: journal only: the try failed to serve `current`; three tries per marker, boot and release,
  then `attempts_spent`.
- `attempts_spent`: no more tries this boot: the procedure.
- `unreadable`: the recovery's evidence or record could not be read or written; repair it only from verified
  evidence: the procedure.
- `unrecognized_marker`: the marker has none of step 2's formats: step 2.
- `longer_than_a_release`: the watchdog's, for any marker older than 30 minutes: the procedure.
