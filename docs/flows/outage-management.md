# Outages

Record and review outages in `src/pyracast/incidents/`. See [stop detection](full-stops.md).

- Choose full outage, inverter stations out (within the station count), panels out (remaining power
  entered in `dc_power`, stored in MWp), grid limit or unknown effect. The reason names untitled
  outages and follows the effect until explicitly chosen.
- Half-open periods begin no earlier than production start. Partial outages may overlap anything.
  Full and unknown-effect outages may overlap only between planned and observed records.
- Only net-export plants can record the [confirmed maximum left](../MARKET.md#a-temporary-export-limit)
  in nonnegative AC MW. Choose grid for dispatch, fault or maintenance for technical limits.
  A zero limit explains zero readings after repair. A positive limit does not. Only a person
  can correct or lift a running limit, which may remain open indefinitely.
- Select an end date and hour, a whole plant day in one press, or an unknown end for an ongoing
  outage or limit. Nothing is preselected. Forecast uses the recorded end.
- Starts up to 14 days ahead require an end and known effect. Future times use whole plant
  hours, ending within a year. `stated_as_estimate` distinguishes running outages' estimated
  ends from advance plans by recording time.
- A full outage stated before its end is `planned`. Once an hour passes, it leaves the forecast when the plant
  averaged above 2 % of that day's AC capacity (`standing.py`); such an hour is scored against the forecast
  without it. The platform notice (`incidents/dbp_notice.py`) ignores this flag (its “Planlı” means entered before
  it began).
- The form collects missing station counts and, without station sizes, missing total inverter
  power. `with_stated_stations` saves these atomically from that capacity row's first day,
  preserving earlier days without station losses. Mark occupied stations for reuse only in
  earlier periods or future jobs.
- Mail, Forecast and Outages ask about a stated end that day and the next. Silence confirms it.
  Skip advance full-stop plans, stations still held elsewhere and plants that remained stopped.
- Capacity in service loses the panels behind each station out by its inverter-power share (else
  equal shares), capped by the lowest panel total; every station out is refused. Capacity edits keep
  records within the row's stations and panels. Training per effect:
  [conventions](../FORECAST_METHOD.md#conventions); forecast:
  [a part of the plant out](../FORECAST_METHOD.md#a-part-of-the-plant-out).
- The meter moves the end of a full outage both ways, right after either changes and daily
  (`src/pyracast/method_forecasts/open_stop_runtime.py`). Two consecutive daylight producing hours end one
  without an end, or before its estimated end, at the first of them. After a stated end that has come, two
  zero hours (or one repeated value below 0.5 % of AC capacity) reopen it, within seven days, and
  screens and mail say so; not under a sun below 15 degrees, where healthy plants read two such hours on 4 % of
  winter days (higher up on 0.4 %), nor where another outage explains them. A gap, invalid values, values corrected
  to production, and shared meters (battery or other source) prove nothing; a stop for the price is never reopened.
  What a person says afterwards outweighs earlier readings. A measured standstill rests the question below,
  measured production after a stated end the one above.
- The meter never ends a partial outage. For equipment losses it raises a question despite the seven-day rest
  (`partial_contradictions.py`): two consecutive daylight hours above 1.05 times what is left, on a
  completed day across the hours the record covers after it was last stated. The first hour is the
  suggested return. Open station losses count together per hour; limits the loss does not lower,
  shared meters and invalid readings do not. “None” holds until the loss changes.
- Every write adds an immutable revision.
- Open losses prompt for a return from the day after entry or change. Forecast offers returns
  and end changes even between questions.
- The plant list links to the newest pending [full stop](full-stops.md), otherwise for administrators
  to the newest recorded question due, by start then id. [Support](support-visit.md) needs editing
  to answer. Viewers can propose an outage. Administrators can record one, link one (settling only
  the question) or say the plant was running.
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
