# Delivery health

Internal workspaces are counted apart from ordinary alarms; shared spending and personal mail stay visible.
Checks marked `customers_only` alarm only for plants that somebody outside Pyracast sees: a standing alarm
of another plant would hide a customer's. The others are counted under `silent`, for review in the console.
Checks of work that stands still count every plant.

One report in `src/pyracast/orchestration/delivery_health.py` feeds the watchdog,
`check_delivery_health` and the read-only console ([platform-console.md](platform-console.md)).

- Healthy means: no alarm, every dispatcher phase succeeded within the lag without a failure
  code, the broker answers, every work queue exists and none holds messages without a consumer. A
  missing phase row or failed items make a phase unhealthy. A
  message that failed for good counts from its twentieth minute. Forecast emails that went wrong and
  other ended work stay listed for seven days.
- `official_schedule_incidents` alarms on unresolved catalogue and active unit failures.
  Only a validated receipt for the same scope resolves one. Stopping moves them
  to `stopped_official_schedule_incidents` without alarm; reopening restores it. `official_schedule_capacity_refused`
  counts plants until a successful projection for that day or a later one.
- Each check in `pyracast.orchestration.delivery_health.CHECKS` shares one condition for count and
  console list and alarms only when operators must act.
- Three alarms ask for the result, whatever stopped it: `regular_mail_not_planned` (no delivery 15 minutes after
  a due daily email, outside a restore hold), `full_stops_not_checked` (the first day waiting for
  [its check](full-stops.md) last changed two days ago; an older day reopened during
  the morning forecasts raises it until they end) and `meter_days_missing` (a connected meter gave
  fewer than 12 hours for each of the last three due days).
- Weather points without a plant alarm too. Each stopped point, open paid incident and paused or
  mismatched credential adds one to `weather_history_stopped`, as do three refusals closed
  within a day by themselves. `weather_without_access`: the free road is refused too.
  Repeated empty replies raise `weather_history_no_data`; three days without a
  timely run of a [source](weather-centres.md) `weather_centre_silent`, three mornings without a hosted
  model `weather_model_silent`.
- A standing restore hold is the alarm `restore_hold`, printed with its recovery id and times, and the
  console's first item ([backups](host-supervision-and-alerting.md#backups)). A delivery skipped after a
  restore raises no alarm; one interrupted by it counts in `failed_notifications`.
- The printed report goes to Cloud Logging: counts and names, never tenant data.
- Overdue checks compare due times with lag; a retry does not renew them. A forecast
  that nobody outside Pyracast sees waits behind all others: `overdue_method_jobs` counts it once no morning
  weather look or forecast runs or ended within five minutes. `failed_method_jobs` excludes
  `pyracast.plants.layout.LAYOUT_REFUSALS`. In `overdue_forecast_updates` no retry, suspension, restoration or
  requeue renews a target's age. `tomorrow_missing` alarms only for enrolled plants with a computable layout
  and a live paid issue at their current location and meter point; `forecasts_stopped` for those with such
  issues only from an earlier one; both name the reason. `production_above_power` (`alarm=False`) lists
  warned and stopped plants by level. Before the first there, `plants_not_forecast_yet` (`alarm=False`) lists
  approved plants refused by `LAYOUT_REFUSALS` or awaiting weather data, method facts or warm-up.
- A forward forecast update that spent its attempts is retried hourly while its day is ahead and counts in
  `failed_forecast_updates` alone: a new try never clears it, only success, a changed target, a refusal, the
  day's end or the plant's removal.
- `past_difference` stops reuse for every plant until the recorded discrepancy is resolved.
  Inspect `past_difference` in the worker and background logs for the first differing field.
- `forecast_version_failed` stands while a plant's newest forecast of a day ahead names a version that failed
  before its own (`pyracast.plants.models.FAILED_VERSIONS`); a newer forecast without one or the day's end
  clears it. A withheld day raises nothing. `forecast_version_broken` alarms once a version has failed for a
  day at two ordinary plants, seen or not, since it last worked for that day: the mailed plants are next.
- Only a recorded resolution clears `meter_identity_contradictions`.
- A new step for the platform administrator goes to `src/pyracast/orchestration/waiting_steps.py`, its
  console link to `STEP_ACTIONS` in `src/pyracast/platform_admin/plant_list.py`.
- The watchdog mails [each fault once at either end](fault-mails.md). Inspect missing, late or failed
  forecasts with `pyracast forecast_method_status` ([forecast-issuance.md](forecast-issuance.md)).

## Shared meter collection
- An unresolved market incident stays visible until a valid answer for its scope; stopped feeds have
  their own count. Valid publication gaps alone raise only `meter_days_missing`.
- Delayed and interrupted checks count public work once per requirement. A night's read is overdue only when
  the market account started no request within the lag or the reads of plants somebody sees no longer fit
  before the night ends, behind all reads of yesterday; the others go on the next night.
  Answers of days before yesterday wait for these reads and the morning's forecasts: `overdue_metering`
  counts them when the account stands still, or both are done and nobody takes them.
- `missing_market_prices` alarms from 15:00 when reads fail or stop: when only tomorrow's day-ahead prices
  are missing, from the first read after 15:45; for yesterday's system marginal price from 15:00, and for
  last month's not read again since its settlement from the 17th.
