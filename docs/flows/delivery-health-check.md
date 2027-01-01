# Delivery health

The single health report feeding the host watchdog, CLI diagnostics, fault emails and the
read-only console ([platform-console.md](platform-console.md)).

## Where

- `src/pyracast/orchestration/delivery_health.py` — `CHECKS` definitions, thresholds and
  report generation (`check_delivery_health`).
- `src/pyracast/orchestration/fault_observation.py` — translates health checks into
  [fault emails](fault-mails.md).
- `src/pyracast/orchestration/waiting_steps.py`, `src/pyracast/platform_admin/plant_list.py`
  (`STEP_ACTIONS`) — operator waiting-step registry and console links.
- `src/pyracast/metering/market_calendar.py` — price and meter check schedules.

## How it works

1. **Healthy contract:** healthy means zero active alarms, every dispatcher phase succeeded
   within lag without a failure code, RabbitMQ responds, every work queue exists and none
   holds messages without a consumer.
2. **Unified check definitions (`CHECKS`):** each entry in
   `pyracast.orchestration.delivery_health.CHECKS` shares one predicate for both its count and
   its console list, alarming only when operators must act.
3. **Outcome-based alarms:** `regular_mail_not_planned`, `full_stops_not_checked`
   ([full-stops.md](full-stops.md)) and `meter_days_missing` alarm on missing outcomes
   regardless of cause. Market incidents (`official_schedule_incidents`, `final_plan_incidents`,
   `meter_identity_contradictions`, `missing_market_prices`, `dollar_rate_unread`) and weather
   checks (`weather_history_stopped`, `weather_without_access`, `weather_history_no_data`,
   `weather_centre_silent`, `older_weather_unread`, `weather_model_silent`) track upstream
   health; open incidents on stopped official schedules move to
   `stopped_official_schedule_incidents` without alarming (distinct from resolved incidents).
4. **Forecast alarms:** `tomorrow_missing` alarms for enrolled computable plants with a live
   paid issue at their current location/meter point; `forecasts_stopped` for plants whose live
   issues are only from an earlier one; `first_forecast_missing`
   (`overdue_first_forecasts.py`) for plants without a forecast of the day after `now - 2h`
   since they [began](forecast-issuance.md), two hours after approval, a computable layout and
   enough usable readings (checked with current weather facts when present, or none at all),
   whatever was tried. Plants waiting for details or
   readings are only listed. `forecast_version_failed` tracks plants whose newest
   ahead forecast names a failed version (`pyracast.plants.models.FAILED_VERSIONS`);
   `forecast_version_broken` alarms once a version fails for a day at two ordinary plants.
   `failed_method_jobs` excludes `pyracast.plants.layout.LAYOUT_REFUSALS`.

## Must hold

- **Customer-alarm isolation:** internal workspaces count apart from ordinary alarms (shared
  spending and personal mail stay visible). `customers_only` checks alarm only for plants
  visible outside Pyracast so internal noise never masks a customer fault; other plants appear
  under `silent` in the console. Work-stopped machinery checks count all plants.
- **No retry-resetting alarms:** overdue and failed checks (`overdue_method_jobs`,
  `overdue_forecast_updates`, `failed_forecast_updates`) must never reset on retry,
  suspension, restoration or requeue — only real resolution (success, changed target, refusal,
  day end, plant removal or validated receipt) clears them.
- **Restore-hold and privacy:** a standing restore hold raises `restore_hold` (first item in
  the console, [backups](host-supervision-and-alerting.md#backups)); deliveries skipped after
  restore do not alarm, while interrupted ones count in `failed_notifications`. Reports sent
  to Cloud Logging carry counts and check names only — never tenant data.
- **Adding an operator step:** register in `waiting_steps.py` and link in
  `plant_list.py` (`STEP_ACTIONS`).

## Check

`pyracast check_delivery_health` prints the current report; `pyracast forecast_method_status`
diagnoses missing, late or failed forecasts ([forecast-issuance.md](forecast-issuance.md)).
