# Forecast email

Who gets the daily forecast, when, and what it says (`src/pyracast/notifications/`).

## Settings
- A plant with forecast email on gets one regular email a day at its send time, 09:00 or a later half hour,
  and updates: none, until the plan is due, or all day.
- A new time already over sends today's email at once if unsent (`regular_plan.py`).
- The first approval switches it on for whoever added the plant, unless already saved.
- Only plants approved at their current location send. A visible list needs its To and Cc reviewed first;
  any Bcc choice or conflict means Bcc (`addressing.py`).
- Turning email on sends no past email; off cancels open ones.
- The operator turns a plant's delivery off at its next midnight
  (`src/pyracast/regions/delivery.py`); every sending rule asks at its own moment. Turned on again, by hand or by
  an accepted [offer](company-offers.md), coming days show at once and the first email leaves at the next send
  time; none between is missing.
- `pyracast preview_forecast_email` mails the administrator a preview.
- Approval, recipients and the [console](platform-console.md) limit are checked again before sending; a
  list over the limit skips. Internal recipients are active platform administrators with a unique verified primary address.

## The daily email
- Only this morning's forecast, being or about to be calculated, holds the email, at most six minutes; no
  late weather run does.
- Without this morning's forecast it carries the saved one with a note; without a total for tomorrow
  it says what the plant lacks or by when an update can follow; without figures, no file.
- A [provisional](forecast-and-comparison.md) day is in no email; today's block is left out. While
  tomorrow is one, or the plant never had a settled forecast, the email is skipped as
  `provisional_forecast`; it leaves if tomorrow settles before its last window closes.
- An email proven unsent is tried again, at most ten minutes apart, until its window closes, the
  message is refused or eight workers in a row die on it. An [uncertain send](../ARCHITECTURE.md#background-work) is never repeated.
- If outages cannot be read by then, tomorrow's forecast leaves as issued, without today, saying since when
  they are unchecked; updates follow once they are read. Emails due together wait once.
- A late email says when it was due. Slots from before a database restore
  ([restore cutoff](host-supervision-and-alerting.md#backups)) are skipped.

## Updated forecasts
- Tomorrow's forecast is compared with the last email that left or may have left. A change counts from 3%
  of the day or over 8% of a daylight hour; an hour under only an unknown effect counts in the
  total alone. A complete forecast replaces an incomplete one or a notice, never the reverse.
- All day adds today's hours from 90 minutes ahead, by the same limits against the whole day's total and
  the last email that carried today.
- Three windows take updates, in Turkish market time (`src/pyracast/plants/plan_source.py`); the last starts
  are 12:25, 15:25 and 19:55. Each takes one for the weather and one whenever a compared day's outage records
  change. The `10:15 UTC` forecast never counts.
- An unfinished email is completed under every answer. The evening window is only for all day and
  completing emails due from 15:30.
- An open or skipped update holds its window; a failed, cancelled or recipientless one gives way to a newer
  change (`delivery_ends.py`).
- An update waits 15 minutes after the last change, at most until a minute before its cutoff;
  if the figures return, none leaves.
- It goes only to that email's remaining recipients, names it, its total, the reason and the changed hours,
  and repeats the forecast, without what cannot be read in time. After an uncertain send it claims no
  arrival.

## Contents
- Use Forecast's figures, names, [display units](plant-details.md#display-units) and rounding in every
  format. Show tomorrow first, stopped hours as zero, incomplete ones as "—" and a later stop as
  planned. No list has night hours, or 0 as its first or last forecast; stopped and incomplete hours
  stay. Name unknown effects beside a full stop. Body tables stay hourly.
- Only the morning issue is current; note stale, incomplete, updating or failed figures. When production
  is behind, both emails repeat Forecast's warning; for a plant fed by files only from the age in
  `src/pyracast/method_forecasts/production_record.py`, with a link, unless a confirmed
  file is being saved.
- Outages, open or just ended as stated, prompt a question with an Outages link, without titles, notes or
  station numbers. Updates ask nothing about an ended full stop.
- One line names what is in service while part of the plant is out and any hour of tomorrow runs; in the
  body, loss questions replace it.
- Both emails and the file say from when tomorrow counts stations or the whole plant back, unless only
  the price stops it.
- Unsent retries keep frozen bytes; prompts answered before sending are dropped. Changed figures or status
  rebuild with the frozen interval and `Message-ID`; an overdue retry, or one past the last update time,
  composes again. Address mismatches stop transmission.
