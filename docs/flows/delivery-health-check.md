# Delivery health

Internal workspace counters are separate from ordinary alarms. Shared spending and personal mail stay visible.

One report in `src/pyracast/orchestration/delivery_health.py` feeds the watchdog, the `check_delivery_health`
command and the console, which only reads it ([platform-console.md](platform-console.md)).

- Healthy means: no alarm check raised, every dispatcher phase succeeded within the lag without a failure
  code, the broker answers, every work queue exists and no work queue holds messages without a consumer. A
  missing phase row or failed items make a phase unhealthy; advisory and informational checks never change
  the verdict.
- `official_schedule_incidents` alarms on unresolved catalogue and active unit failures.
  Only a validated receipt for the same scope resolves one. Stopping moves unresolved incidents
  to `stopped_official_schedule_incidents` without alarm. Reopening restores the alarm immediately.
  Missing data and unproven consistency raise neither. `official_schedule_capacity_refused` counts
  affected plants under their current configuration and capacity until a successful projection
  for that day or a later one.
- Each check is one entry in `pyracast.orchestration.delivery_health.CHECKS`, whose one condition serves the
  count and the console list, so they cannot disagree. Make it an alarm only when the operator must act: a
  customer's own empty or over-limit recipient list never pages.
- Weather checks stay active even with no plants. Each stopped point, open paid incident and paused or
  mismatched credential adds one to `weather_history_stopped`. Repeated empty replies raise
  `weather_history_no_data`. The advisory `weather_history_load_limit` counts points blocked by
  their entry or repair limit. All three link to the affected items in Settings.
- A standing restore hold is the alarm `restore_hold`, printed with its recovery id and times, and the
  console's first item ([backups](host-supervision-and-alerting.md#backups)). It follows the 20-minute rule
  below: the restore that set it has already told its operator. A delivery recorded as skipped after a
  restore raises no alarm; one whose send a restore interrupted counts in `failed_notifications`.
- `weather_grid_cell_changed` counts open occurrences once each, regardless of age, plants or active
  feeds. It never pages. Review the evidence at `/admin/weather-grid/`.
- The printed report goes to Cloud Logging: counts and names only, never tenant data, addresses or keys.
- Overdue checks compare a job's due time with the lag. Work that waits by design moves its due time while
  it waits, as a reminder waiting for the morning forecast and a collection held for it do; a check never
  excuses a designed wait. Morning updates have the overdue, interrupted and failed checks that collections
  have, listed by plant. `failed_method_jobs` excludes failed morning jobs whose stored `last_error` is one
  of `pyracast.plants.layout.LAYOUT_REFUSALS` while keeping `no_configuration`, `facts_incomplete` and
  runtime faults alarming. `tomorrow_missing` alarms only for an enrolled plant that already has a live paid
  issue at its current location and measurement basis and a computable layout. Withdrawing the
  weather behind the site's altitude can hold issuance but leaves the plant enrolled.
  There is no timing exemption. Approved plants refused by `LAYOUT_REFUSALS`, and forecastable plants in supported
  time zones waiting for weather data, method facts or warming up before their first live paid issue on that basis, appear
  under `plants_not_forecast_yet` (`alarm=False`), disjoint from `tomorrow_missing`; waiting for weather data
  or method facts adds no step to `steps_waiting_for_platform_admin`.
- The `plants_not_forecast_yet` count and console explanations use the same approved plants with reasons
  from `src/pyracast/method_forecasts/readiness.py`, including plants waiting for production data.
- `meter_identity_contradictions` counts active approved plants with unresolved settlement evidence.
  Follow the plant link to Production data. Only a recorded resolution clears the contradiction.
  Disconnect, removal, retries and later directory reads leave it open.
- An unresolved plant code requires a local check problem on that plant. Another plant's live or
  held connection using the same code never raises this step. Confirmed matches waiting for
  automatic connection require no operator action. The count, list and review links use the same
  local reasons.
- A new step waiting for the platform administrator needs its `WaitingStep` member, query and decision in
  `src/pyracast/orchestration/waiting_steps.py` and its console link in `STEP_ACTIONS`
  (`src/pyracast/platform_admin/read_models.py`); the check and the alert stay unchanged.
- The watchdog sends a failure only once it has lasted 20 minutes: waiting steps as their own, less frequent
  warning and any other as delivery unhealthy ([DEPLOYMENT.md](../DEPLOYMENT.md#alert-events)). A
  `notifications` heal held back by mail in flight raises no alert of its own: it proceeds within a lease and
  a mail exchange of the last claim, or is reported `not_restarted` once the mail outlasts every sender, and
  the work it leaves shows as lasting overdue or interrupted mail. Inspect a plant listed without a forecast,
  with late weather or a delayed or failed morning update with `pyracast forecast_method_status`
  ([forecast-issuance.md](forecast-issuance.md)).

## Shared meter collection
- An unresolved market incident stays visible through retries and consumer removal. Resolution
  requires a valid answer for its scope. Stopped feeds retain their incidents in a separate
  informational count until reopening. Valid publication gaps alone never trigger an alarm.
- Delayed and interrupted checks count public work once per requirement. Review the feed and its
  incident in Market collection before requesting a check.
