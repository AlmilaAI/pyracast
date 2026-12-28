# Forecast email

## Settings

- Send daily at 09:00 or a later half hour. Updates run until plan filing, all day or never.
  Moving delivery earlier sends today's unsent mail immediately (`regular_plan.py`).
- First approval opens Settings and enables unconfigured mail for the member who added the plant,
  otherwise the company's administrator, never our address (`first_schedule.py`).
  Require approval at the current location. Review visible To and Cc. Use Bcc for conflicts and
  Bcc choices.
- Switching off cancels open mail. Operator withdrawal takes effect at the plant's next midnight.
  Resumption by hand or [offer](company-offers.md) shows coming days at once and mails at the next slot.
- `pyracast preview_forecast_email` sends a preview whose stop link only explains the preview.
  Delivery rechecks approval, recipients and the [console](platform-console.md) limit; an over-limit
  list skips. Internal mail goes to active platform administrators with a unique verified primary address.

## The daily email

- Wait up to six minutes for unfinished morning forecasts. Use the newest forecast begun by
  send time or flag the saved one. Explain missing totals or the next update. Without figures, omit the file.
- Skip a [provisional](forecast-and-comparison.md) forecast for tomorrow and slots without a
  settled forecast started by send time (`provisional_forecast`). Send if tomorrow settles before the last window closes.
- Retry mail proven unsent at most ten minutes apart until cutoff, refusal or eight consecutive worker
  deaths. Never repeat an [uncertain send](../ARCHITECTURE.md#background-work).
- If outages are unreadable, send only tomorrow as issued, state when checks stopped and update
  after recovery. Concurrent emails wait once. Read partial-outage meter contradictions separately
  before delivery locks in a short transaction. Omit that line on lock contention or failure.
- Check today's planned stops against completed meter hours before taking delivery locks.
  If the reading fails or the plan changes, retain the recorded plan. Describe equipment in service
  only when the stored assumptions still match the figures.
- For a company already told its [trial](company-offers.md) is ending, name the last email's day.
  If that day falls away, three days' emails or the next to leave announce continuation.
- Late mail names its due time. Skip slots before the [restore cutoff](host-supervision-and-alerting.md#backups).

## Updated forecasts

- Compare tomorrow with the last email that left or may have left. A change means at least 3% of the
  day, or over 20% of a daylight hour and over 2% of AC capacity, or over 8% after that day's outage
  records change. Hours under only an unknown effect count only toward the total.
  A complete forecast replaces an incomplete one or a notice.
- All-day updates also compare hours from 90 minutes ahead against today's total and last email carrying today.
- The three Turkish market windows start their last update by 12:25, 15:25 and 19:55. Each takes one
  weather update and one per change to a compared day's outage records. Sales compare both eligible
  days. Material outage changes proceed after the quiet period. Early weather and late production
  wait for the pre-bid round to end, become impossible or reach 12:10, even without WeatherNext.
- Every mode completes unfinished mail. The evening window serves all-day updates and completes mail
  due from 15:30. Open or skipped updates hold their window. Failed, cancelled or recipientless ones
  give way to newer changes (`delivery_ends.py`).
- Wait 15 minutes from the last change, at most until one minute before cutoff. Skip if figures revert.
- Repeat the forecast for the original email's remaining recipients and name that email, its total,
  the reason and changed hours. After an uncertain send, claim no arrival.

## Contents

- Match Forecast's figures, names, [display units](plant-details.md#display-units) and rounding.
  Show tomorrow first, zero for stopped hours and “—” for incomplete hours. Omit night hours.
  Body tables stay hourly. Show each counted grid maximum at its recorded precision and its period, including zero export,
  in the message and attachment. A limit creates no separate mailing.
- Note saved, stale, incomplete, updating or failed figures. Repeat Forecast's warnings for late or
  implausible production, respecting file-only age in `production_record.py`.
- Open or just ended outages prompt a question linking to Outages without titles or notes.
  Name what's in service and when tomorrow counts stations or the plant back, except price-only stops.
- Unsent retries keep frozen bytes and drop answered prompts. Changed figures or status rebuild
  within the frozen interval and keep the Message-ID. An overdue retry composes again.

## Stopping mail

- Both emails name the workspace that added the address and link to privacy and a confirmation page.
  Opening it changes nothing. Shared mail asks for the reader's own address even after another is erased.
  Matching and nonmatching addresses receive the same response.
- Stopping removes that address from the plant's pending envelopes, including workspace members,
  and sends confirmation. A transmission already started can finish. The administrator in office at
  transmission gets one notice and learns if nobody gets the enabled mail. An administrator can resume
  on request, with addresses hidden until reviewed.
- A stop follows its person to a confirmed new address (`email_replacement.py`).
- After 90 days, the sweep removes ended deliveries' rendered mail and addresses. History keeps the
  count from handoff. The sweep fills missing counts before removing older addresses.
