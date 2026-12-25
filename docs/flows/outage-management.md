# Outages

Recorded outages and the review of possible ones (`src/pyracast/incidents/`); how a stop of the whole plant is
found is in [full-stops.md](full-stops.md).

- Every outage states one effect: full outage, inverter stations out (within the station count), some panels
  out (the rest stored in MWp, entered in `dc_power`), or effect unknown. The type names an outage without a
  title and follows the effect until a person chooses it. Periods are half-open, from the production start
  date on; open outages have no end. Full and unknown-effect outages cannot overlap each other, except a plan
  and a recorded one; partial ones cover whole plant days and may overlap anything.
- A full outage stated before its end is a plan (`planned`): whole plant hours, up to 14 days ahead, one or
  several intervals, named by its reason. Forecasts and mails count it at once. Once an hour passes, the plan
  leaves it when the plant produced, on average above 2 % of that day's AC capacity (`standing.py`); such an
  hour is scored against the forecast without the plan. Readings never move its stated end, and ended early or
  approved late it stays a plan. Without its end it becomes an open outage.
- Whoever reports a full outage of today or yesterday without its end says whether it lasts through tomorrow:
  “No” ends it at midnight, “Yes” leaves it open and tomorrow at zero.
- A job on some stations may be stated ahead too, with its last day, within the same 14 days. A loss that began
  without an end takes none beyond tomorrow: an expected day changes no forecast. No reading tells whether some
  stations stood, so such a job is not `planned`.
- On the morning after such a job, or after a full outage that was reported once it had begun, the mail and
  Outages ask whether it ran over: “Still out” or “Still stopped” reopens the record and lowers the forecast,
  silence leaves it ended. Stations another record holds, or a plant that stood since, are not asked about.
- Daily capacity in service loses the panels behind each distinct station out, by its recorded share of the
  inverter power (else equal shares), capped by the lowest panel total; every station out is
  refused. Capacity edits keep records within the row's stations and panels. Training per effect:
  [FORECAST_METHOD.md](../FORECAST_METHOD.md#conventions); the second figure:
  [forecast-and-comparison.md](forecast-and-comparison.md).
- An open full outage is compared with the readings right after either changes and once a day
  (`src/pyracast/method_forecasts/open_stop_runtime.py`). It ends at the first of two consecutive daylight
  hours that produced. Production that only ran on from the recorded start until the outage was recorded,
  corrected or invalid values, and meters also carrying a battery or another source end nothing. After a
  person reopens it, only later hours count; an end a person was entering meanwhile outweighs it. A measured
  standstill (two such hours at zero or one value below 0.5 % of AC capacity) rests the question below.
- Every write adds an immutable revision; past reads see the one known then.
- An open outage is asked about until its return is recorded: a full outage by day and hour, a partial loss by
  the first whole day it counts as in service. Recorded partial returns change by edit.
- When an administrator reports only some stations back (`stations_back`), one transaction gives those an ended
  record from the same start and leaves the rest open, answered. A proposed return covers all.
- An administrator's “Still so”, “Still out”, “Still stopped” or “Not yet”
  appends an `OpenLossAnswer`, on an open outage without changing the forecast. The question rests seven plant
  days or until an earlier expected return day; entering or moving that day rests it alike. Any change of the
  recorded loss state (`loss_state_key`) ends the hold without reviving earlier answers.
- An open partial outage may carry an expected return day after its start day. Forecasts ignore it and it closes
  nothing. That day both screens ask if it is back; “Not yet” consumes the day.
- Viewers read the state without the question and only propose a return. Pending open edits or cancellations
  block new proposals and show their approval link.
- Outage and capacity changes mark affected approved plants for [replay](forecast-issuance.md). Admin writes
  and approvals return `forecast_update`; `change_follow_up` says which email tells of changed daylight hours
  ([forecast-email.md](forecast-email.md#updated-forecasts)). Writes or proposals affecting over 31 eligible
  live forecast days require atomic confirmation
  (`409 outage_update_confirmation_required`, repeated with `confirm_large_update=true`); pending proposals
  show `forecast_update_impact`.
- An administrator answers the question about a [full stop](full-stops.md) with a new outage, one already
  recorded or `The plant was running`, which alone can be taken back; a member answers by proposing the outage.
