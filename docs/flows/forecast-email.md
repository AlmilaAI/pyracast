# Forecast email

Who gets the daily forecast, when, and what it says (`src/pyracast/notifications/`).

## Settings
- Every plant with forecast email on gets one regular email a day at 09:30 local time
  (`REGULAR_SEND_TIME` in `send_window.py`), and an updated forecast only when the figures change.
- Only plants approved at their current location send. A save carries the revision and member set it was
  opened at, so a stale form cannot restore a removed member. A visible list needs its To and Cc
  reviewed first. In `addressing.py` any Bcc choice or conflict means Bcc.
- Turning email on never sends a past slot. Turning it off cancels every open email.
- Approval, recipients and the [console](platform-console.md) limit are checked again before sending, and
  can only shorten the list. A plant over the limit skips until its list fits. Internal recipients need an
  active platform administrator account with a unique verified primary address.

## The daily email
- A local day gets one regular email. One that could not leave at 09:30 leaves as soon as it can the same
  day; after local midnight it is recorded as missed.
- It waits up to 15 minutes for the morning forecast job. When that ends without a forecast, the email
  carries the saved forecast with a note. Without a total for tomorrow it says by when an update can
  still follow; without any figure it has no file.
- A [provisional](forecast-and-comparison.md) day is in no email. While tomorrow is one, the regular email
  is skipped as `provisional_forecast`; the same one leaves if tomorrow settles by 15:25.
- An email proven unsent is tried again, at most ten minutes apart, until its window closes, also when the
  sender account is refused. A refused message ends it, and so does a worker that dies from the eighth try
  on. An [uncertain send](../ARCHITECTURE.md#background-work) is never repeated.
- An email that arrives late says when it was due. Slots from before a database restore
  ([restore cutoff](host-supervision-and-alerting.md#backups)) are skipped.

## Updated forecasts
- The current forecast is compared with the last email that left or may have left. A change counts from 3%
  of the day's total or over 8% of any shared daylight hour; an hour under only an unknown effect counts in
  the total alone. A record that moves no figure sends nothing. A complete forecast always replaces an
  incomplete one or a notice, never the reverse.
- Two market gates take updates, before bids close and before the plan is due, in Turkish market time
  (`src/pyracast/plants/plan_source.py`): the last start is 12:25 and 15:25. Each takes one for the weather
  and a further one whenever tomorrow's outage records change. The hidden `10:15 UTC` forecast never counts.
- An open or skipped update holds its gate; a failed or cancelled one gives way to a newer change
  (`src/pyracast/notifications/delivery_ends.py`).
- An update waits 15 minutes after the last change, but never past the last minute before its cutoff. If
  the figures return to what was sent, nothing goes out. A change after 12:25 waits for the plan gate; one
  after 15:25 is not mailed.
- It goes only to recipients of the email it replaces who may still receive it, names that email and its
  total, repeats the whole forecast and is never a plain notice. After an uncertain send it does not claim
  the earlier one arrived.
- Customer history leaves out updates that were not needed; only a genuine miss raises an alarm.

## Contents
- Use Forecast's live issued figures at the current location and basis, committed versions and
  known overlays. Keep names, [display units](plant-details.md#display-units) and half-away-from-zero
  rounding consistent across formats. Show tomorrow first, stopped hours as zero and incomplete hours
  as "—", naming a stop that has not begun as planned. The body leaves out the night; the workbook lists
  every hour of tomorrow, zero at night and empty where the forecast is missing. Name an unknown effect
  beside a full stop. Body tables stay hourly when workbooks carry quarters.
- Only the morning issue is current; note stale, incomplete, updating or failed figures. When
  production is behind, both emails repeat Forecast's latest usable production warning without an
  import link; a failed production read logs a fault and omits only the warning.
  Open partial losses and full outages prompt a recorded-state question with an Outages link and
  expected return day when reached, without titles, notes or station numbers; omit damaged prompts.
- Stored figure identities survive rendered-mail trimming. Unsent retries keep frozen bytes and drop
  answered prompts. Changed figures or status rebuild with the frozen interval and `Message-ID`; an
  overdue retry, or one that crosses the last update time, composes again. Address
  mismatches stop transmission.
- `pyracast preview_forecast_email` emails the administrator's verified primary address and writes nothing.
