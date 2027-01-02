# Forecast email

See [at-most-once delivery](../ARCHITECTURE.md#background-work),
[returns](returned-email.md).

## Where

- `src/pyracast/notifications/` — `send_window.py`, `regular_plan.py`, `first_schedule.py`
  (slots, windows, initial schedule); `update_assessment.py`, `update_delivery.py`,
  `delivery_ends.py`; `jobs.py`, `email_replacement.py`.
- `src/pyracast/retention.py` — post-delivery cleanup.

## Settings

- Delivery starts at 09:00 or a later half hour. Significant changes trigger updates until
  filing, all day or never. Moving delivery earlier sends today's unsent mail immediately (`regular_plan.py`).
- First approval opens Settings and auto-starts delivery only for eligible ordinary plants with
  no prior saved delivery-off setting (`first_schedule.py`; default recipient is creator or
  workspace admin; Bcc wins To/Cc/Bcc conflicts). Internal workspaces and plants with no
  eligible recipient do not auto-start (internal mail goes only to active platform admins with
  a unique verified primary address).
- Turning delivery off cancels open mail; console withdrawal takes effect at the plant's next
  midnight — except during a [restore hold](host-supervision-and-alerting.md#backups), when it
  takes effect immediately. Resuming manually or via [offer](company-offers.md) reveals
  upcoming days at once and mails at the next slot.

## How it works

1. **Daily email:** waits briefly for unfinished morning forecasts, sends the newest forecast
   started by send time (or flags a saved one; omits attachment without figures), names a
   late one's forecast time, says "in preparation" only while the morning round works, skips
   [provisional](forecast-and-comparison.md) tomorrows until settled before cutoff, and names
   trial end dates or continuations ([company-offers.md](company-offers.md)).
2. **Updates (`update_assessment.py`, `update_delivery.py`):** compare tomorrow (and remaining
   daylight today for all-day mode) against the last possible send across the three Turkish
   market windows, waiting out the quiet period and skipping if figures revert. Open or skipped
   updates hold their window; failed/cancelled/recipientless ones yield (`delivery_ends.py`).
3. **Contents:** match Forecast figures, [display units](plant-details.md) and rounding
   (tomorrow first, daylight only, zero for stopped hours, "—" for incomplete, grid maxima
   listed without triggering separate mail). Prompt open/just-ended outages (except price-only
   stops, which are named as such; see [low-price-stops.md](low-price-stops.md)).

## Must hold

- Warn before figures in preview, both bodies and workbook totals. Give tomorrow's saved
  slot in plant time if known. Name tomorrow when slots differ. Report recalculation
  failures separately.
- **At send time** recheck current-location approval, delivery settings and recipient
  authorization. Skip over-limit lists. Update emails send only to still-authorized recipients of the
  original email; retries never widen the recipient set, and changed roles downgrade to Bcc
  when needed.
- **Retries and restore safety:** retry only proven-unsent mail until cutoff, refusal or
  worker-death limit — never repeat an uncertain send. Skip slots at or before the
  [restore cutoff](host-supervision-and-alerting.md#backups).
- **Graceful outage degradation:** if outages are unreadable, send tomorrow as issued, state
  when checks stopped and update after recovery. Partial-outage meter contradictions read
  outside delivery locks and omit on contention.
- **Frozen retries and privacy:** unsent retries keep frozen bytes (dropping answered prompts)
  and preserve `Message-ID` on rebuild; overdue retries recompose. Every mail links a
  confirmation stop page (GET changes nothing; matching/nonmatching addresses answer alike).
  Stopping removes that address from pending envelopes, notifies the admin if nobody remains,
  and follows confirmed address changes (`email_replacement.py`). Retention sweeps purge
  rendered bytes and addresses while preserving recipient counts.

## Check

`pyracast preview_forecast_email` sends a preview whose stop link only explains the preview.
