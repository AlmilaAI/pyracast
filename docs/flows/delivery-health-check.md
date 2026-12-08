# Delivery health

One report in `src/pyracast/orchestration/delivery_health.py` feeds the watchdog, the `check_delivery_health`
command and the console, which only reads it ([platform-console.md](platform-console.md)).

- Healthy means: no alarm check raised, every dispatcher phase succeeded within the lag without a failure
  code, the broker answers and every work queue exists. A missing phase row or failed items make a phase
  unhealthy; advisory and informational checks never change the verdict.
- Each check is one entry in `pyracast.orchestration.delivery_health.CHECKS`, whose one condition serves the
  count and the console list, so they cannot disagree. Make it an alarm only when the operator must act: a
  customer's own empty or over-limit recipient list never pages.
- The printed report goes to Cloud Logging: counts and names only, never tenant data, addresses or keys.
- A new step waiting for the platform administrator needs a `pyracast.orchestration.waiting_steps.WaitingStep`
  member, its decision in `pyracast.orchestration.waiting_steps._plant_steps` and its console link in
  `pyracast.platform_admin.read_models.STEP_ACTIONS`; the check and the alert stay unchanged.
- The watchdog sends waiting steps as their own, less frequent warning and any other failure as delivery
  unhealthy ([DEPLOYMENT.md](../DEPLOYMENT.md#alert-events)). Inspect a plant listed without a forecast or
  with late weather with `pyracast forecast_method_status` ([forecast-issuance.md](forecast-issuance.md)).
