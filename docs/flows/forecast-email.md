# Forecast email

Who gets the daily forecast, when, and what it says (`src/pyracast/notifications/`).

## Settings
- A plant with forecast email on gets one regular email a day around 09:30 local time, at the latest
  10:00 (`send_window.py`), and an updated forecast only when the figures change.
- The first approval switches it on for whoever added the plant, unless settings are saved.
- Only plants approved at their current location send. A stale form restores no removed member. A
  visible list needs its To and Cc reviewed first. In `addressing.py` any Bcc choice or conflict means Bcc.
- Turning email on sends no past slot; off cancels open emails.
- `pyracast preview_forecast_email` mails a preview to the administrator only.
- Approval, recipients and the [console](platform-console.md) limit are checked again before sending, and
  can only shorten the list. A plant over the limit skips until its list fits. Internal recipients need an
  active platform administrator account with a unique verified primary address.

## The daily email
- While tomorrow's forecast lacks a late run, the email waits for the next
  [look](forecast-issuance.md#when-a-morning-runs). No wait lasts beyond 09:55, which leaves
  five minutes for a second attempt. One held up longer leaves as soon as possible until midnight.
- Without this morning's forecast it carries the saved one with a note. Without a total for tomorrow it
  says what the plant lacks, else by when an update can follow; without figures it has no file.
- A [provisional](forecast-and-comparison.md) day is in no email; for today the block is left out. While
  tomorrow is one, or the plant never had a settled forecast, the email is skipped as
  `provisional_forecast`; it leaves if tomorrow settles by 15:25.
- An email proven unsent is tried again, at most ten minutes apart, until its window closes, also when
  the sender account is refused or our own data is unreadable. A refused message or eight workers in a row
  that die on it end it. An [uncertain send](../ARCHITECTURE.md#background-work) is never repeated.
- If outages cannot be read by 09:55, tomorrow's forecast leaves as issued, without today, saying
  since when they are unchecked; once they are read, updates follow as usual.
- A late email says when it was due. Slots from before a database restore
  ([restore cutoff](host-supervision-and-alerting.md#backups)) are skipped.

## Updated forecasts
- The current forecast is compared with the last email that left or may have left. A change counts from 3%
  of the day's total or over 8% of any shared daylight hour; an hour under only an unknown effect counts in
  the total alone. A complete forecast always replaces an incomplete one or a notice, never the reverse.
- Two market gates take updates, before bids close and before the plan is due, in Turkish market time
  (`src/pyracast/plants/plan_source.py`): the last start is 12:25 and 15:25. Each takes one for the weather
  and one whenever tomorrow's outage records change. The hidden `10:15 UTC` forecast never counts.
- An open or skipped update holds its gate; one that failed, was cancelled or had no usable recipients
  gives way to a newer change (`delivery_ends.py`).
- An update waits 15 minutes after the last change, at most until a minute before its cutoff.
  If the figures return, nothing goes out.
- It goes only to that email's recipients who may still receive it, names it and its total and repeats the
  whole forecast. After an uncertain send it does not claim that one arrived.

## Contents
- Use Forecast's issued figures and overlays, with the same names,
  [display units](plant-details.md#display-units) and rounding in every format. Show tomorrow first,
  stopped hours as zero, incomplete hours as "—" and a stop not yet begun as planned. The body leaves
  out the night; the workbook lists every hour of tomorrow, empty without a forecast. Name
  unknown effects beside a full stop. Body tables stay hourly.
- Only the morning issue is current; note stale, incomplete, updating or failed figures. When
  production is behind, both emails repeat Forecast's one warning. A plant fed by files gets it only
  from the age in `src/pyracast/method_forecasts/production_record.py`, with a link, or as a metered
  plant when that cannot be read in time.
- Open partial losses and full outages prompt a question with an Outages link and
  expected return day when reached, without titles, notes or station numbers; omit damaged prompts.
- One line names what is in service while tomorrow's total counts on less than the whole plant; in the
  body, questions about every counted loss replace it.
- Stored figure identities survive rendered-mail trimming. Unsent retries keep frozen bytes; prompts
  answered before sending are dropped. Changed figures or status rebuild with the frozen interval
  and `Message-ID`; an overdue retry, or one past the last update time, composes again. Address
  mismatches stop transmission.
