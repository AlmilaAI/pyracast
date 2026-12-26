# Forecast email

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
  change. Sale updates judge both eligible days together. Material outage changes proceed immediately
  after the quiet period. Early weather and late production wait until the pre-bid round ends,
  becomes impossible or reaches 12:10, even without WeatherNext.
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

## Stopping mail

- Each forecast and update names the workspace that added the address and links to privacy and to a
  confirmation page. Opening the link changes nothing. An email sent to several addresses asks the
  reader for their own, even if a recipient's account was erased. The answer is the same whether the
  address matches a recipient or not.
- Stopping applies to that address on that plant, including addresses supplied by workspace membership.
  It removes the address from pending envelopes and cannot undo a transmission already started. The
  stopped address receives a confirmation. The administrator in office at transmission receives one
  notice, which says if nobody now gets the enabled email. The administrator can resume the address from
  the plant's forecast email settings if asked. Resuming hides the list until it is reviewed again.
