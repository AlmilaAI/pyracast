# Forecast email

Who gets the daily forecast, when, and what it says (`src/pyracast/notifications/`).

## Settings
- Every plant with forecast email on gets one regular email a day at 09:30 local time
  (`REGULAR_SEND_TIME` in `send_window.py`), and an updated forecast only when the figures change.
  Settings hold on or off, recipients and language.
- Only plants approved at their current location send. A save carries the revision and member set it was
  opened at, so a stale form cannot restore a removed member. A visible list needs its To and Cc
  reviewed first. In `addressing.py` any Bcc choice or conflict means Bcc. Plain ASCII addresses
  compare in lowercase.
- Turning email on never sends a past slot. Turning it off cancels every open email.
- Approval, recipients and the [console](platform-console.md) limit are checked again before sending, and
  can only shorten the list. A plant over the limit skips until its list fits. Internal recipients need an
  active platform administrator account with a unique verified primary address.

## The daily email
- A local day gets one regular email. One that could not leave at 09:30 leaves as soon as it can the same
  day; after local midnight it is recorded as missed.
- It waits up to 15 minutes for the morning forecast job. When that ends without a forecast, the email
  carries the saved forecast with a note; without any figures it is a plain notice. Waiting spends no
  attempt and never requests weather.
- A refused attempt is tried again for about 90 minutes. A worker that stops before transmission gives
  the email back. Once transmission starts, an [uncertain send](../ARCHITECTURE.md#background-work) is
  never repeated.
- An email that arrives late says when it was due. Slots from before a database restore
  ([restore cutoff](host-supervision-and-alerting.md#backups)) are skipped.

## Updated forecasts
- After a confirmed email for tomorrow, the current forecast is compared with the last one sent. A change
  counts from 3% of the day's total or over 8% of any shared daylight hour; an hour under only an unknown
  effect counts in the total alone. Stops, plans and cancellations have no other rule: a record that moves
  no figure sends nothing. A complete forecast always replaces an incomplete one or a notice, never the
  reverse.
- At most one update goes out before bids close and one before the plan is due, in Turkish market time
  (`src/pyracast/plants/plan_source.py`): the last start is 12:25 and 15:25. The hidden `10:15 UTC`
  forecast never counts as a change.
- An update waits 15 minutes after the last change, but never past the last minute before its cutoff. If
  the figures return to what was sent, nothing goes out. A change after the cutoff waits for the next one.
- An update waits while another email of the plant is being handed over. After an uncertain send no
  replacement goes out.
- It goes only to recipients of the email it replaces who may still receive it, names that email, repeats
  the whole forecast and is never a plain notice. The workbook name carries its clock.
- Plants suspended when a cutoff came due get none for it. Customer history leaves out updates that were
  not needed; only a genuine miss raises an alarm. Operators see each decision, without a resend control.

## Contents
- Use Forecast's live issued figures at the current location and basis, committed versions and
  known overlays. Keep names, [display units](plant-details.md#display-units) and half-away-from-zero
  rounding consistent across formats. Show tomorrow first, stopped hours as zero and incomplete hours
  in range as "—", naming a stop that has not begun as planned, excluding zero shoulders outside
  Forecast's range. Name an unknown effect beside a full stop. Repeated clocks carry offsets.
  Body tables stay hourly when workbooks carry quarters; freeze the interval. Distinguish
  duplicate shortened workspace names with the plant number. Preheaders carry tomorrow's total.
- Only the morning issue is current; note stale, incomplete, updating or failed figures. When
  production is behind, both emails repeat Forecast's latest usable production warning without an
  import link; a failed production read logs a fault and omits only the warning. The pages' provisional
  mark is not in the email.
  Open partial losses and full outages prompt a recorded-state question with an Outages link and
  expected return day when reached, without titles, notes or station numbers; omit damaged prompts.
  A stop is asked about from the day after it was last stated, never minutes after it was entered.
- Stored figure identities survive rendered-mail trimming. Unsent retries keep frozen bytes and drop
  answered prompts. Changed figures or status rebuild with the frozen interval and `Message-ID`; an
  overdue retry composes again. Address mismatches stop transmission.
- `pyracast preview_forecast_email` emails the administrator's verified primary address and writes nothing.
