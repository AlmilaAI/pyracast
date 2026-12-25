# Delivery health

Internal workspaces are counted apart from ordinary alarms; shared spending and personal mail stay visible.

One report in `src/pyracast/orchestration/delivery_health.py` feeds the watchdog,
`check_delivery_health` and the read-only console ([platform-console.md](platform-console.md)).

- Healthy means: no alarm check raised, every dispatcher phase succeeded within the lag without a failure
  code, the broker answers, every work queue exists and none holds messages without a consumer. A
  missing phase row or failed items make a phase unhealthy; advisory checks never change the verdict.
- `official_schedule_incidents` alarms on unresolved catalogue and active unit failures.
  Only a validated receipt for the same scope resolves one. Stopping moves them
  to `stopped_official_schedule_incidents` without alarm; reopening restores it. `official_schedule_capacity_refused`
  counts plants until a successful projection for that day or a later one.
- Each check in `pyracast.orchestration.delivery_health.CHECKS` shares one condition for count and
  console list, reads the time only from its window and alarms only when operators must act.
- Three alarms ask for the result, whatever stopped it: `regular_mail_not_planned` (no delivery 15 minutes after
  a due daily email, outside a restore hold), `full_stops_not_checked` (the first day waiting for
  [its check](full-stops.md) last changed two days ago; an older day reopened during
  the morning forecasts raises it until they end) and `meter_days_missing` (a connected meter gave no
  complete day among the last three due).
- Production file imports count exhausted attempts of the last 24 hours, expired leases and unstarted waits
  past the quiet-and-lease window plus lag.
- Weather checks stay active without plants. Each stopped point, open paid incident and paused or
  mismatched credential adds one to `weather_history_stopped`, as do three refusals closed
  within a day by themselves. `weather_without_access`: the free road is refused too.
  Repeated empty replies raise `weather_history_no_data`. Advisory
  `weather_history_load_limit` counts points at a limit.
- A standing restore hold is the alarm `restore_hold`, printed with its recovery id and times, and the
  console's first item ([backups](host-supervision-and-alerting.md#backups)). A delivery skipped after a
  restore raises no alarm; one interrupted by it counts in `failed_notifications`.
- `unchecked_outage_notifications` counts the day's emails that left with unreadable outages,
  until those are read.
- The printed report goes to Cloud Logging: counts and names, never tenant data, addresses or keys.
- Overdue checks compare due times with lag; designed waits move their due time without exemption. Morning
  updates share overdue, interrupted and failed checks. A forecast that nobody outside Pyracast sees waits
  behind all others: `overdue_method_jobs` and `tomorrow_missing` count it once no morning weather
  look or forecast runs or ended within five minutes. Morning method alarms exclude shadow slots, and `failed_method_jobs` excludes
  `pyracast.plants.layout.LAYOUT_REFUSALS` while keeping `no_configuration`, `facts_incomplete` and
  runtime faults alarming. `overdue_forecast_updates` leaves
  internal workspaces out and alarms on active, approved, configured plants with forward work or dirty history
  over 30 minutes, or a background update past 24 hours; no retry, suspension, restoration or requeue renews
  a target's age. `delayed_shadow_updates` (`alarm=False`) surfaces a mailed plant's missing or unfinished shadow
  slot after `SHADOW_DUE_AFTER`. `tomorrow_missing` alarms only for enrolled plants with a computable layout
  and a live paid issue at their current location and meter point; `forecasts_stopped` for those with such
  issues only from an earlier one. Before the first there, `plants_not_forecast_yet` (`alarm=False`) lists
  approved plants refused by `LAYOUT_REFUSALS` or awaiting weather data, method facts or warm-up. Reasons
  come from `src/pyracast/method_forecasts/readiness.py`.
- A forward forecast update that spent its attempts is retried hourly while its day is ahead.
  `failed_forecast_updates` alarms from the spent attempts, so a new try never clears it: only success, a
  changed target, a refusal, the day's end or the plant's removal does. `overdue_forecast_updates` leaves
  these rows out.
- `forecast_version_failed` alarms while a plant's newest forecast of a day ahead names a version that failed
  before its own (`pyracast.plants.models.FAILED_VERSIONS`); a newer forecast without one or the day's end
  clears it. A withheld day, such as one whose source came late, raises nothing.
- `meter_identity_contradictions` counts active approved plants with unresolved settlement evidence.
  Only a recorded resolution clears it.
- A new step for the platform administrator goes to `src/pyracast/orchestration/waiting_steps.py`, its
  console link to `STEP_ACTIONS` in `src/pyracast/platform_admin/read_models.py`.
- After 20 minutes the watchdog reports waiting steps as a warning and everything else as delivery unhealthy
  ([DEPLOYMENT.md](../DEPLOYMENT.md#alert-events)). Inspect missing, late or failed forecasts with
  `pyracast forecast_method_status` ([forecast-issuance.md](forecast-issuance.md)).

## Shared meter collection
- An unresolved market incident stays visible until a valid answer for its scope; stopped feeds have
  their own informational count. Valid publication gaps alone raise only `meter_days_missing`.
- Delayed and interrupted checks count public work once per requirement. A night's read is overdue only when
  the market account started no request within the lag or the reads of plants somebody sees no longer fit
  before the night ends, behind all reads of yesterday; the others go on the next night.
  Answers of days before yesterday wait for these reads and the morning's forecasts: `overdue_metering`
  counts them when the account stands still, or both are done and nobody takes them.
- `missing_market_prices` alarms from 15:00 when reads fail or stop; when only tomorrow is missing, from the
  first read after 15:45, the latest publication.
