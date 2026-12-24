# Forecast email

Who gets the daily forecast, when, and what it says (`src/pyracast/notifications/`).

## Settings
- A plant with forecast email on gets one regular email a day at its send time, 09:00 or a later half hour,
  and updates unless the firm wants none.
- A new time already over sends today's email at once if it has not left (`regular_plan.py`).
- The first approval switches it on for whoever added the plant, unless already saved.
- Only plants approved at their current location send. A stale form restores no removed member. A
  visible list needs its To and Cc reviewed first; any Bcc choice or conflict means Bcc (`addressing.py`).
- Turning email on sends no past email; off cancels open ones.
- `pyracast preview_forecast_email` mails a preview to the administrator only.
- Approval, recipients and the [console](platform-console.md) limit are checked again before sending. A
  plant over the limit skips until its list fits. Internal recipients are
  active platform administrators with a unique verified primary address.

## The daily email
- The email never waits for a late weather run. Only a calculation still running, or a failed one about to
  be repeated, holds it, at most six minutes, so that a refused send can be repeated within ten. One held
  up longer leaves as soon as possible until midnight.
- Without this morning's forecast it carries the saved one with a note. Without a total for tomorrow it
  says what the plant lacks, else by when an update can follow; without figures, no file.
- A [provisional](forecast-and-comparison.md) day is in no email; for today the block is left out. While
  tomorrow is one, or the plant never had a settled forecast, the email is skipped as
  `provisional_forecast`; it leaves if tomorrow settles by 15:25.
- An email proven unsent is tried again, at most ten minutes apart, until its window closes, also when
  the sender account is refused or our data unreadable. A refused message or eight workers in a row
  that die on it end it. An [uncertain send](../ARCHITECTURE.md#background-work) is never repeated.
- If outages cannot be read by then, tomorrow's forecast leaves as issued, without today, saying since when
  they are unchecked; updates follow once they are read.
- A late email says when it was due. Slots from before a database restore
  ([restore cutoff](host-supervision-and-alerting.md#backups)) are skipped.

## Updated forecasts
- A firm that wants none still gets an unfinished email completed.
- The current forecast is compared with the last email that left or may have left. A change counts from 3%
  of the day's total or over 8% of any shared daylight hour; an hour under only an unknown effect counts in
  the total alone. A complete forecast replaces an incomplete one or a notice, never the reverse.
- Two market gates take updates, before bids close and before the plan is due, in Turkish market time
  (`src/pyracast/plants/plan_source.py`): the last start is 12:25 and 15:25. Each takes one for the weather
  and one whenever tomorrow's outage records change. The `10:15 UTC` forecast never counts.
- An open or skipped update holds its gate; one that failed, was cancelled or had no usable recipients
  gives way to a newer change (`delivery_ends.py`).
- An update waits 15 minutes after the last change, at most until a minute before its cutoff.
  If the figures return, none goes out.
- It goes only to that email's remaining recipients, names it and its total and repeats the whole forecast.
  After an uncertain send it does not claim that one arrived.

## Contents
- Use Forecast's issued figures, overlays, names,
  [display units](plant-details.md#display-units) and rounding in every format. Show tomorrow first,
  stopped hours as zero, incomplete ones as "—" and a stop not yet begun as planned. The body leaves
  out the night; the workbook lists every hour of tomorrow, empty without a forecast. Name
  unknown effects beside a full stop. Body tables stay hourly.
- Only the morning issue is current; note stale, incomplete, updating or failed figures. When production
  is behind, both emails repeat Forecast's warning; for a plant fed by files only
  from the age in `src/pyracast/method_forecasts/production_record.py`, with a link, or as a metered
  plant when that cannot be read in time.
- Open losses and outages prompt a question with an Outages link and the expected return day when reached,
  without titles, notes or station numbers; omit damaged prompts.
- One line names what is in service while tomorrow's total counts on less than the whole plant; in the
  body, questions about each loss replace it.
- Stored figure identities survive rendered-mail trimming. Unsent retries keep frozen bytes; prompts
  answered before sending are dropped. Changed figures or status rebuild with the frozen interval
  and `Message-ID`; an overdue retry, or one past the last update time, composes again. Address
  mismatches stop transmission.
