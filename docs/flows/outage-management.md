# Outages

Recorded outages and the review of possible ones (`src/pyracast/incidents/`); how a stop of the whole plant is
found: [full-stops.md](full-stops.md).

- Every outage states one effect: full outage, inverter stations out (within the station count), some panels out
  (the rest stored in MWp, entered in `dc_power`), or effect unknown. The type names an untitled outage and follows
  the effect until a person chooses it. Periods are half-open, from the production start date on; open outages have
  no end. Full and unknown-effect outages cannot overlap each other, except a plan and a recorded one; partial ones
  cover whole plant days and may overlap anything.
- A full outage stated before its end is a plan (`planned`): whole plant hours, up to 14 days ahead, one or several
  intervals. Forecasts and mails count it at once. Once an hour passes, the plan leaves it when the plant averaged
  above 2 % of that day's AC capacity (`standing.py`); such an hour is scored against the forecast without the plan.
  Readings never move its end; ended early or approved late it stays a plan, without its end it becomes an open
  outage. The platform notice (`incidents/dbp_notice.py`) ignores this flag (its “Planlı” means entered before
  it began) and counts one plant, not a portfolio.
- An open full outage of today or yesterday states whether it lasts through tomorrow: “No” ends it at
  midnight, “Yes” leaves tomorrow at zero.
- A job on some stations may be stated ahead too, with its last day, within the same 14 days. A loss that began
  without an end takes none beyond tomorrow. No reading tells whether some stations stood, so such a job is not
  `planned`.
- Without a station count or total inverter power (when station sizes are not recorded), the administrator's
  outage form asks for what is missing and saves it with the outage or not at all (`with_stated_stations`), from
  that capacity row's first day on; earlier days without station outages do not change. It marks stations an open
  record holds out; only a job, or a period before that record, takes them again.
- The morning after such a job, or a full outage reported once begun, mail, Forecast and Outages ask whether it ran
  over: “Still out” or “Still stopped” reopens the record and lowers the forecast. Stations another record holds,
  or a plant that stood since, are not asked about.
- Daily capacity in service loses the panels behind each station out, by its recorded share of the inverter power
  (else equal shares), capped by the lowest panel total; every station out is refused. Capacity edits keep records
  within the row's stations and panels. Training per effect:
  [FORECAST_METHOD.md](../FORECAST_METHOD.md#conventions), of a forecast day:
  [a part of the plant out](../FORECAST_METHOD.md#a-part-of-the-plant-out); the other figure:
  [forecast-and-comparison.md](forecast-and-comparison.md).
- An open full outage is compared with the readings right after either changes and once a day
  (`src/pyracast/method_forecasts/open_stop_runtime.py`). It ends at the first of two consecutive daylight
  hours that produced. Production that only ran on from the recorded start until the outage was recorded,
  corrected or invalid values, and meters also carrying a battery or another source end nothing. After a
  person reopens it, only later hours count; an end a person was entering meanwhile outweighs it. A measured
  standstill (two such hours at zero or one value below 0.5 % of AC capacity) rests the question below.
- Every write adds an immutable revision.
- An open outage is asked about from the day after it was recorded or changed until its return is recorded: a full
  outage by day and hour, a partial loss by first whole day in service. With no question due, Forecast still
  offers the return. The plant list marks these questions for administrators only.
- When an administrator reports only some stations back (`stations_back`), one transaction gives those an ended
  record from the same start and leaves the rest open, answered. A proposed return covers all.
- An administrator's “Still so”, “Still out”, “Still stopped” or “Not yet”
  appends an `OpenLossAnswer`, on an open outage without changing the forecast. The question rests seven plant
  days or until an earlier expected return day; entering or moving that day rests it alike. Any change of the
  recorded loss state (`loss_state_key`) ends the hold without reviving earlier answers.
- An open partial outage may carry an expected return day after its start day. Forecasts ignore it. That day both
  screens ask if it is back; “Not yet” consumes it.
- Viewers only propose a return. Pending open edits or cancellations block new proposals and show their approval
  link.
- Outage and capacity changes mark affected approved plants for [replay](forecast-issuance.md). Admin writes
  and approvals return `forecast_update`; `change_follow_up` says which email tells of changed daylight hours
  ([forecast-email.md](forecast-email.md#updated-forecasts)). Writes or proposals affecting over 31 eligible
  live forecast days require atomic confirmation
  (`409 outage_update_confirmation_required`, repeated with `confirm_large_update=true`); pending proposals
  show `forecast_update_impact`.
- A [full stop](full-stops.md) question takes a new outage, one already recorded or `The plant was running`.
