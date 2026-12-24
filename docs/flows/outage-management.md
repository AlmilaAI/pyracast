# Outages

Recorded outages and the review of possible ones (`src/pyracast/incidents/`); how a stop of the whole plant is
found is in [full-stops.md](full-stops.md).

- Every outage states one effect: full outage, inverter stations out (within the station count), some panels out
  (the rest stored in MWp, entered in `dc_power`), or effect unknown. A title is optional; the type names an
  outage without one and follows the effect until a person chooses it (a full outage or an unknown effect asks for
  it). Periods are half-open, from the production start date on; open outages have no end. Full and unknown-effect
  outages cannot overlap each other, except a plan and a recorded one; partial ones cover whole plant days and may
  overlap anything.
- A full outage stated before its end is a plan (`planned`): whole plant hours, up to 14 days ahead, one or
  several intervals, named by its reason. Forecasts and mails count it at once, also beside an open outage.
  Once an hour passes, the plan leaves it when the plant produced, on average above 2 % of that day's AC
  capacity (`standing.py`); such an hour is scored against the forecast without the plan. Readings never move
  its stated end, and ended early or approved late it stays a plan. Without its end it becomes an open outage.
- Daily capacity in service loses the panels behind each distinct station out, by its recorded share of the
  inverter power (equal shares when none is recorded), capped by the lowest panel total; every station out is
  refused. Capacity edits keep station records within one count and panel totals under the row's panels. Training per effect: [FORECAST_METHOD.md](../FORECAST_METHOD.md#conventions); the
  second figure: [forecast-and-comparison.md](forecast-and-comparison.md).
- An open full outage is compared with the readings right after either changes and once a day
  (`src/pyracast/method_forecasts/open_stop_runtime.py`). It ends at the first of two consecutive daylight
  hours that produced. Production that only ran on from the recorded start until the outage was recorded,
  corrected or invalid values, and meters also carrying a battery or another source end nothing. After a
  person reopens it, only later hours count; an end a person was entering meanwhile outweighs it. A measured
  standstill (two such hours at zero or one constant value below 0.5 % of AC capacity) rests the question
  below.
- Every write adds an immutable revision; past reads see the revision known then.
- An open outage is asked about until its return is recorded: a full outage by day and hour, a partial loss by
  the first whole day it counts as in service, tomorrow at the latest (the only choice on its first day). A return
  can be recorded while the question rests; recorded partial returns change by edit.
- When an administrator reports only some of a record's stations back (`stations_back`), one transaction gives
  those an ended record from the same start and leaves the rest in the open one, which counts as answered that
  day. Past days keep every station; a proposed return covers the whole record.
- For administrators (or editing support visits), “Still so” or “Still out”, “Still stopped” and “Not yet”
  append an `OpenLossAnswer` (`POST .../still-open/`) without a revision or forecast change. The question rests seven
  plant days (or until an earlier expected return day), returning at plant midnight; entering or moving that day
  rests it alike, an edit of the note alone does not. The hold follows the
  recorded loss state (`loss_state_key`): a change of it, a return, a cancellation or a reopen ends the hold
  without reviving earlier answers. Read-only support visits get one refusal (`403 support_read_only`) at the
  support-strip editing switch.
- An open partial outage may carry an expected return day after its start day; the form asks for it when a
  record is edited. Closed, full and unknown-effect records hold none. Forecasts ignore it and it closes
  nothing. On that day both screens ask if it is back, prefill the return form and offer administrators
  “Not yet”, which consumes the day (stale edits or proposals carrying it fail).
- Viewers read the state without the question and only propose a return; a receipt with an approval link
  replaces it. Pending open edits or cancellations block new proposals and show their approval link.
- Outage and capacity changes mark affected approved plants for [replay](forecast-issuance.md). Admin writes
  and approvals return `forecast_update`; `change_follow_up` says which email tells of changed daylight
  hours still to come today or tomorrow ([forecast-email.md](forecast-email.md#updated-forecasts)), or that none
  will and a person must. Writes or proposals affecting over 31 eligible live forecast days require atomic confirmation (`409 outage_update_confirmation_required`, retried with
  `confirm_large_update=true` on the same idempotency key); pending proposals show `forecast_update_impact`.
- An administrator answers the question about a [full stop](full-stops.md) with a new outage, one already
  recorded or `The plant was running`, which alone can be taken back; a member answers by proposing the outage.
