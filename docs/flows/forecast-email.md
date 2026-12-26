# Forecast email

Who gets the daily forecast, when, and what it says (`src/pyracast/notifications/`).

## Settings
- A plant with it on gets one regular email a day at its send time, 09:00 or a later half hour,
  and updates: none, until the plan is due, or all day.
- A new time already over sends today's email at once if unsent (`regular_plan.py`).
- The first approval switches it on for whoever added the plant, unless already saved.
- Only plants approved at their current location send. A visible list needs its To and Cc reviewed;
  any Bcc choice or conflict means Bcc.
- Off cancels open emails.
- The operator ends a plant's delivery at its next midnight (`src/pyracast/regions/delivery.py`). Back on, by
  hand or an accepted [offer](company-offers.md), coming days show at once; the first email leaves at the
  next send time.
- `pyracast preview_forecast_email` mails a preview.
- Approval, recipients and the [console](platform-console.md) limit are checked again before sending; a
  list over the limit skips. Internal recipients are active platform administrators with a unique verified primary address.

## The daily email
- Only this morning's forecast, while unfinished, holds the email, at most six minutes.
- It carries the newest forecast begun by its send time, however late it leaves (at 09:00 the
  morning's), or the saved one with a note; without a total for tomorrow
  it says what the plant lacks or by when an update can follow; without figures, no file.
- A [provisional](forecast-and-comparison.md) day is in no email. While tomorrow is one, or no settled forecast
  had begun by the send time, the email is skipped as `provisional_forecast`; it leaves if tomorrow settles before its last window closes.
- An email proven unsent is tried again, at most ten minutes apart, until its window closes, the
  message is refused or eight workers in a row die on it. An [uncertain send](../ARCHITECTURE.md#background-work) is never repeated.
- If outages cannot be read by then, tomorrow's forecast leaves as issued, without today, saying since when
  they are unchecked; updates follow once read. Emails due together wait once.
- Once the company was told, it says when the last one comes ([trial](company-offers.md)). If that day falls
  away, the emails of three days, or the next to leave, say that they go on.
- A late email says when it was due. Slots from before a database restore
  ([restore cutoff](host-supervision-and-alerting.md#backups)) are skipped.

## Updated forecasts
- Tomorrow's forecast is compared with the last email that left or may have left. A change counts from 3%
  of the day or over 20% of a daylight hour and over 2% of the plant's AC capacity, or over 8% once that
  day's outage records changed; an hour under only an unknown effect counts in the total alone. A complete
  forecast replaces an incomplete one or a notice, never the reverse.
- All day adds today's hours from 90 minutes ahead, by the same limits against the whole day's total and
  the last email that carried today.
- Three windows take updates, in Turkish market time (`src/pyracast/plants/plan_source.py`); last starts
  12:25, 15:25 and 19:55. Each takes one for the weather and one whenever a compared day's outage records
  change. The sale gate considers tomorrow and, for all-day updates, today's tradable hours
  together. A material outage change need not wait for weather. Early weather and late production wait
  for the pre-bid round to finish or be ruled out. At 12:10 a change over the company threshold
  can send one sale update even without WeatherNext. The sending limit remains 12:25.
- An unfinished email is completed under every answer. The evening window is only for all day and
  completing emails due from 15:30.
- An open or skipped update holds its window; a failed, cancelled or recipientless one gives way to a newer
  change (`delivery_ends.py`).
- An update waits 15 minutes after the last change, at most until a minute before its cutoff;
  if the figures return, none leaves.
- It goes only to that email's remaining recipients, names it, its total, the reason and the changed hours,
  and repeats the forecast. After an uncertain send it claims no arrival.

## Contents
- Use Forecast's figures, names, [display units](plant-details.md#display-units) and rounding in every
  format. Show tomorrow first, stopped hours as zero and incomplete ones as "—". No list has night
  hours; stopped and incomplete hours stay. Body tables stay hourly.
- Note saved, stale, incomplete, updating or failed figures. When production
  is behind, or above what the plant's details allow, both emails repeat Forecast's warning;
  the first for a plant fed by files only from the age in
  `src/pyracast/method_forecasts/production_record.py`.
- Outages, open or just ended as stated, prompt a question with an Outages link, without titles or notes;
  one line names what is in service.
- Both emails and the file say from when tomorrow counts stations or the whole plant back, unless only
  the price stops it.
- Unsent retries keep frozen bytes but drop prompts answered since. Changed figures or status rebuild with
  the frozen interval and `Message-ID`; an overdue retry composes again.
