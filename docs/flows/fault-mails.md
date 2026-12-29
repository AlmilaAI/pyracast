# A fault from its beginning to its end

Turning [delivery health](delivery-health-check.md) checks into deduplicated start/end
operator emails via Cloud Logging.

## Where

- `src/pyracast/orchestration/standing_faults.py` — `HealthFault` state machine (`LASTING`
  wait, batching, start/end notices and acknowledgement).
- `src/pyracast/orchestration/fault_observation.py` — feeds health checks into
  `standing_faults.Observation`, including `immediate` and `by_detail` exceptions.

## How it works

1. Only the watchdog's `check_delivery_health --record` writes `HealthFault` rows (console
   page views never write). A standing fault ends only when a report able to read that check
   no longer sees it (failed reports end nothing; an unreachable broker leaves queue faults
   open; a restore hold leaves `regular_mail_not_planned` open). Failed forecast emails are
   one-shot events told once per delivery.
2. `Check.told` decides whether a check mails both ends, start only (e.g. a broken forecast
   version that clears once it succeeds anywhere), or nothing (console only). Mailed checks
   are those needing immediate action or risking customer mail/forecasts, plus any customer
   plant affected over a day without another mailed fault.
3. Ordinary standing faults wait for `LASTING` (longer than heals, releases or catch-up) or
   repeated appearances in a day before mailing start, batch additional plants in the gather
   window, and mail end once clear for `LASTING`.

## Must hold

- **Immediate per-source exception (`fault_observation.py`):**
  `immediate=("weather_centre_silent",)` and `by_detail=("weather_centre_silent",)` bypass
  the `LASTING` wait on **both** start and end and track each silent weather source
  independently.
- **At-most-once cloud delivery:** a notice keeps its number until the log accepts its line
  and the watchdog records `fault_notice_sent`, so rejected lines retry while Cloud Monitoring
  mails each notice number once. At most one start and one end wait at a time (Cloud
  Monitoring drops a third new mail within a minute); a waiting end withdraws if the fault
  returns.
- **Privacy and state integrity:** fault mails travel through Cloud Logging so they never name
  a plant (they link the console, which does). Check conditions must never depend on fields
  mutated by retries (such as a retried job's `available_at` alone).
