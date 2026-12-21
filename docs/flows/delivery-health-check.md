# Delivery health

Internal workspace counters are separate from ordinary alarms. Shared spending and personal mail stay visible.

One report in `src/pyracast/orchestration/delivery_health.py` feeds the watchdog,
`check_delivery_health` and the read-only console ([platform-console.md](platform-console.md)).

- Healthy means: no alarm check raised, every dispatcher phase succeeded within the lag without a failure
  code, the broker answers, every work queue exists and none holds messages without a consumer. A
  missing phase row or failed items make a phase unhealthy; advisory and informational checks never change
  the verdict.
- `official_schedule_incidents` alarms on unresolved catalogue and active unit failures.
  Only a validated receipt for the same scope resolves one. Stopping moves unresolved incidents
  to `stopped_official_schedule_incidents` without alarm. Reopening restores the alarm immediately.
  Missing data and unproven consistency raise neither. `official_schedule_capacity_refused` counts
  affected plants under their current configuration and capacity until a successful projection
  for that day or a later one.
- Each check in `pyracast.orchestration.delivery_health.CHECKS` shares one condition for count and
  console list, uses the window only through mapped values and alarms only when operators must act
  (an empty or over-limit customer recipient list never pages).
- Production file imports join the compiled query for exhausted attempts (`stopped` /
  `attempts_exhausted` finished in the last 24 hours), expired leases (`analysing` / `writing`,
  unexpired and unfenced) and unstarted waits past the 45-minute quiet-and-lease window plus lag
  (excluding `review`, expired and fenced rows), with internal workspaces counted apart.
- Weather checks stay active even with no plants. Each stopped point, open paid incident and paused or
  mismatched credential adds one to `weather_history_stopped`. Repeated empty replies raise
  `weather_history_no_data`. Advisory `weather_history_load_limit` counts points blocked by entry or
  repair limits. All three link to affected items in Settings.
- A standing restore hold is the alarm `restore_hold`, printed with its recovery id and times, and the
  console's first item ([backups](host-supervision-and-alerting.md#backups)). It follows the 20-minute rule
  below: the restore that set it has already told its operator. A delivery recorded as skipped after a
  restore raises no alarm; one whose send a restore interrupted counts in `failed_notifications`.
- `weather_grid_cell_changed` counts open occurrences once each, regardless of age, plants or active
  feeds. It never pages. Review the evidence at `/admin/weather-grid/`.
- The printed report goes to Cloud Logging: counts and names only, never tenant data, addresses or keys.
- Overdue checks compare due times with lag; designed waits move their due time without exemption.
  Morning updates share overdue, interrupted and failed checks, listed by plant; morning method
  alarms (`overdue_method_jobs`, `interrupted_method_jobs`, `failed_method_jobs`,
  `weather_key_refused`) exclude shadow slots, and `failed_method_jobs` excludes
  `pyracast.plants.layout.LAYOUT_REFUSALS` while keeping `no_configuration`, `facts_incomplete` and
  runtime faults alarming. `overdue_forecast_updates` (`scope="plants"`, `alarm=True`, internal separate)
  flags active, approved, configured plants with forward work or dirty history over 30 minutes, or a
  background update past 24 hours; new targets age from the later of introducing revision and
  activation (mark or issue publication), and outstanding targets keep their age across retries,
  suspension, restoration and requeue. `delayed_shadow_updates` (`delay`, `alarm=False`) surfaces a missing or
  unfinished shadow slot after `SHADOW_DUE_AFTER` (60 minutes). `tomorrow_missing` alarms only for
  enrolled plants with a live paid issue at their current location and basis and a computable
  layout; withdrawn altitude weather can hold issuance without unenrolling. Approved plants refused
  by `LAYOUT_REFUSALS` or awaiting weather data, method facts or warm-up in a supported time zone
  before their first live paid issue appear under `plants_not_forecast_yet` (`alarm=False`),
  disjoint from `tomorrow_missing`, adding no `steps_waiting_for_platform_admin` step.
- `plants_not_forecast_yet` count and console explanations share `src/pyracast/method_forecasts/readiness.py`
  reasons, including plants awaiting production data.
- `meter_identity_contradictions` counts active approved plants with unresolved settlement evidence;
  follow the plant link to Production data. Only a recorded resolution clears it—disconnect,
  removal, retries and later directory reads leave it open.
- Unresolved plant codes require a local check problem on that plant; another plant's live or held
  connection never raises one, and confirmed matches awaiting automatic connection need no action.
  Count, list and review links share local reasons.
- `outage_reference_unresolved` (`alarm=False`, internal apart) lists approved plants whose
  automatic outage reference is refused, out of area or blocked, with its reason. Only
  `paired_reference_unavailable` and `satellite_access_unavailable` add `outage_reference_missing`
  to `steps_waiting_for_platform_admin`.
- A new step waiting for the platform administrator needs its `WaitingStep` member, query and decision in
  `src/pyracast/orchestration/waiting_steps.py` and its console link in `STEP_ACTIONS`
  (`src/pyracast/platform_admin/read_models.py`); the check and alert stay unchanged.
- Watchdog alerts after 20 minutes: waiting steps as a slower warning, others as delivery unhealthy
  ([DEPLOYMENT.md](../DEPLOYMENT.md#alert-events)). A `notifications` heal held back by mail in flight
  proceeds within a lease and exchange, or reports `not_restarted` once mail outlasts senders, leaving
  overdue or interrupted mail. Inspect missing, late or failed forecasts with `pyracast forecast_method_status`
  ([forecast-issuance.md](forecast-issuance.md)).

## Shared meter collection
- An unresolved market incident stays visible through retries and consumer removal. Resolution
  requires a valid answer for its scope. Stopped feeds retain their incidents in a separate
  informational count until reopening. Valid publication gaps alone never trigger an alarm.
- Delayed and interrupted checks count public work once per requirement. Review the feed and its
  incident in Market collection before requesting a check.
