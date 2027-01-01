# Full stops

## Where

- `src/pyracast/outage_engine/stops.py` — stop detection rule and version.
- `src/pyracast/method_forecasts/stop_judgement_runtime.py`, `stop_light.py` — `judge_stops`
  execution and shared UTC-day satellite light cache.
- `src/pyracast/orchestration/kinds.py` — `STOP_JUDGEMENT` job definition.
- `src/pyracast/incidents/stop_decisions.py` — `StopDecision` storage, expiry and undo.
- `src/pyracast/plants/standing.py`, `false_zeros.py` — `ProducingLine` threshold and
  false-zero exclusion.
- `src/pyracast/retention.py` — satellite light row retention.

## How it works

1. New, imported, corrected or withdrawn readings (and corrected locations, post-judgement
   capacity/battery/second-source changes or hours that a changed loss of stations or panels
   gives back) mark the plant in the write transaction from the earliest changed timestamp.
2. `judge_stops` judges completed past days from the mark (today waits for day-end; morning
   forecasts take priority) using meter mean power at or below `ProducingLine` while every
   present satellite product confirms sufficient daylight, extending across adjacent dimmer
   hours and across a night when the next morning also stands. The line follows the power in
   service, so what still runs during a recorded loss of stations or panels is no stop.
   Missing readings prove nothing and break a stop within its day.
3. Share satellite light per weather point and UTC day. Re-fetch only recent deliveries. Never query future hours.
4. Each proven stop writes one versioned `StopDecision`. Qualifying recent stops surface on
   Forecast, Comparison, [Outages](outage-management.md) and the regular daily email (if
   standing through yesterday's dusk; update emails never ask).

### Repeated midday zeros

For learning alone (`src/pyracast/method_forecasts/standing_hours.py`), use remaining solar-only Istanbul readings through the cutoff. Count hours starting 06–18 against inverter power (DC if unknown).
Require seven days with six hours above 2% and three interruptions within seven calendar days.
Each interruption needs ≥4 zeros at 10–14 and some hour reaching 10%.
After ≥4 midday hours reach 50%, omit only exact 06–18 zeros on interrupted days. Another four-zero noon suspends this until the next return.

## Must hold

- Only meter and satellite together prove stops or trigger questions.
- **When no question is asked:** skip if covered by any outage record (even cancelled) or
  uncancelled plan, previously refused, behind a shared meter (battery or second source), or
  explained by zero/negative prices across most proven hours on a `paid_market_price` day,
  or around a [stop at low prices](low-price-stops.md) that the system entered.
  Fixed-price, unlicensed or unrecorded-scheme plants have no price reason to stand and are
  asked.
- **Non-resetting expiry:** questions ask only while the last standing interval ended within
  the recency window matching the nightly meter refresh ([epias-collection.md](epias-collection.md)).
  Imports, edits or re-judgements never reset that clock; the dispatcher retires expired
  questions even without new readings, and undo (available for its bounded window) never
  reopens an expired question.
- **False zeros vs real stops:** answering "The plant was running" stores a refusal covering
  the entire zero run (across dim/silent days) until production returns: no re-asking,
  excluded from [forecast training](../FORECAST_METHOD.md) and error scoring
  (`false_zeros.py`), and surfaced under [delivery health](delivery-health-check.md). A
  recorded outage outweighs it. Every other proven stop leaves training once production
  resumes (except shared-meter plants). Both answering and undo trigger forecast and past-day
  recomputation.
- **Configuration switches:** judgement waits for prior meter history copy (excluding failed
  or paused days); disconnecting leaves unbacked decisions intact, reconnecting re-judges all.
