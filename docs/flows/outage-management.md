# Outages

Recorded outages and the review of possible ones (`src/pyracast/incidents/`); how a stop of the whole plant is
found: [full-stops.md](full-stops.md).

- Every outage states one effect: full outage, inverter stations out (within the station count), some panels out
  (the rest stored in MWp, entered in `dc_power`), or effect unknown. The reason names an untitled outage and
  follows the effect until a person chooses it. Periods are half-open, from the production start date on. Full and
  unknown-effect outages cannot overlap each other, except a planned and a recorded one; partial ones cover whole
  plant days and may overlap anything.
- One form records them all, and an outage has one end: day and hour (some stations or panels: the last whole
  day), or not known. The form asks which, without a preselected answer. No end means it goes on; the forecast
  follows the end that stands and changes with it.
- An outage may start up to 14 days ahead; it then needs an end and a known effect. Future times are whole plant
  hours, the end at most a year ahead. The end of an outage already running is an estimate, that of a job entered
  ahead a plan; `stated_as_estimate` tells them apart by the time of recording.
- A full outage stated before its end is `planned`. Once an hour passes, it leaves the forecast when the plant
  averaged above 2 % of that day's AC capacity (`standing.py`); such an hour is scored against the forecast
  without it. The platform notice (`incidents/dbp_notice.py`) ignores this flag (its “Planlı” means entered before
  it began) and counts one plant, not a portfolio.
- Without a station count or total inverter power (when station sizes are unrecorded), the outage form
  asks for what is missing and saves it atomically (`with_stated_stations`) from that capacity row's
  first day on; earlier days without station outages do not change. It marks stations held out by an
  running record; only a job ahead or an earlier period reuses them.
- Once a stated end has come, mail, Forecast and Outages ask that day and the next whether it is over. Silence
  counts as over: the forecast already follows the end. “Production resumed” or “Back in service” confirms it in
  one press, another end or “not known” moves it, “Still out” or “Still stopped” takes it away. Not asked:
  the planned end of a full outage entered ahead, stations another record holds, a plant that stood since.
- Daily capacity in service loses the panels behind each station out by its inverter-power share (else
  equal shares), capped by the lowest panel total; every station out is refused. Capacity edits keep
  records within the row's stations and panels. Training per effect:
  [FORECAST_METHOD.md](../FORECAST_METHOD.md#conventions); the second figure:
  [forecast-and-comparison.md](forecast-and-comparison.md).
- The meter moves the end of a full outage both ways, right after either changes and daily
  (`src/pyracast/method_forecasts/open_stop_runtime.py`). Two consecutive daylight producing hours end one
  without an end, or with an estimate still ahead, at the first of them. After a stated end that has come, two
  zero hours (or one repeated value below 0.5 % of AC capacity) reopen it, within seven days; Outages, Forecast
  and mail then say so and take a new end. A gap, corrected or invalid values, and shared meters (battery or other
  source) prove nothing; a stop for the price is never reopened. What a person says afterwards outweighs earlier
  readings. A measured standstill rests the question below, measured production after a stated end the one above.
- The meter never ends a partial outage; it raises a question despite the seven-day rest
  (`partial_contradictions.py`): two consecutive daylight hours above 1.05 times what is left, on a
  completed day after the loss began and was last stated. The first is the suggested return.
  Open station losses count together; limits the loss does not lower, shared meters and invalid readings
  do not. “None” holds until the loss changes.
- Every write adds an immutable revision.
- An outage without an end is asked about from the day after recording or change until its return: full outages
  by day and hour, partial losses by first whole day in service. Without a question due, Forecast still offers
  return. The plant list marks questions for administrators only.
- Reporting only some stations back (`stations_back`) atomically gives those an ended record from the
  same start and leaves the rest open, answered. A proposed return covers all.
- “Still so” appends an `OpenLossAnswer` without changing the forecast, resting the question seven plant days. Any
  change of `loss_state_key` ends the hold without reviving earlier answers.
- Viewers only propose returns; pending open edits or cancellations block new proposals and link to
  their approval.
- Outage and capacity changes mark affected approved plants for [replay](forecast-issuance.md). Admin
  writes and approvals return `forecast_update`; `change_follow_up` names the email covering changed
  daylight hours ([forecast-email.md](forecast-email.md#updated-forecasts)). Writes or proposals
  affecting over 31 eligible live forecast days require atomic confirmation
  (`409 outage_update_confirmation_required`, repeated with `confirm_large_update=true`); pending
  proposals show `forecast_update_impact`.
- A [full stop](full-stops.md) question takes a new outage, one already recorded or `The plant was running`.
