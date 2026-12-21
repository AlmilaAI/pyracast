# Forecast email

Daily recipients and timing (`src/pyracast/notifications/`).

## Settings
- Email switches on only for a plant approved at its current location; one back in review sends none.
- Saves bind to schedule revision and member set, so a stale form cannot restore removed members. Visible
  lists save only when To and Cc match the preview.
- Placement follows `src/pyracast/notifications/addressing.py`: any Bcc choice or conflict means Bcc.
- Setting changes advance effective time without backfilling slots. Turning email off cancels open mails
  and removing a time cancels that time's; uncertain sends stay uncertain. Other changes recheck at claim
  and send.
- Only plain ASCII addresses are accepted, with ASCII lower-casing; each spelling is a separate recipient.
- The console sets one recipient limit ([platform-console](platform-console.md)); plants over it skip
  emails until their list fits.

## Sending
- Internal workspace recipients must be active platform administrators with a unique verified primary
  address; both checks narrow recipients without redirection.
- Each slot gets one delivery, retried and sent at most once
  ([ARCHITECTURE](../ARCHITECTURE.md#background-work)): uncertain attempts never repeat and inbox delivery
  is not promised. Sends stay within the slot's plant-local day
  (`src/pyracast/notifications/send_window.py`); after midnight waiting rows skip and attempts stop.
- Deliveries held open by a restored database, and slots at or before a lifted restore hold's cutoff, skip
  as "Delivery could not be confirmed after recovery"; transmitting sends end uncertain
  ([backups](host-supervision-and-alerting.md#backups)).
- A delivery first handled over one heartbeat lag past its preparation deadline is late: it gets one fixed
  wait and notes when it was due. After a delivery has waited for a forecast update, lag past its deadline
  never renews the wait; its deadline moves to `now` so it sends immediately. History's late flag marks
  sends after scheduled time.
- Email waits inside its preparation window for the morning forecast (including an in-flight post-grid
  check) and for due or running forecast updates on its selected days
  ([forecast-issuance](forecast-issuance.md)). Unprepared deliveries and unsent prepared retries both wait
  for due updates (excluding plain fallback notices and failed, refused, suspended or exhausted updates).
  Waits never cross the local day, enter the final heartbeat lag, or start weather requests.
- Composition uses the same forward figure reader as Forecast at its locked moment: for today and tomorrow
  it selects the newest live paid issued forecast at the current location and basis issued and labelled by
  then, with its highest committed version (never promoting an older issue), and overlays every known full
  stop or unknown-effect outage on that local day, including elapsed full stops. Totals, intervals, headers
  and formats follow `display_units` ([plant-details](plant-details.md#display-units)), rounding half away
  from zero. Only that morning's issue is current; unknown effects note exclusion without edit hints.
  Pending or failed updates add a compact note (`Updating` / `Could not update. Showing the forecast as of
  ...`) to text, HTML and workbook; update-reader faults log, skip waiting, and degrade only that day's
  status without dropping figures.
- Subject, body and workbook header name plant and workspace (the attachment filename names the plant),
  adding the plant number only on duplicate shortened workspace names (ignoring case and binned plants).
- The body lists tomorrow's positive daylight hours (hourly even on 15-minute plants) with the figure in
  force and a hidden preheader carrying tomorrow's total; the Excel workbook puts tomorrow first. Stale
  mails note when the forecast was last updated; fresh mails omit data timestamps, per-day basis and
  assumption notes. Non-resting open partial losses show one record-true counted-state question under
  tomorrow's figure (no titles, notes or station numbers) and an Outages link; an arrived expected return
  day adds only that day. Damaged evidence logs a fault and omits affected text; other non-database prompt
  errors log `notification_open_loss_prompt_failed` and omit prompts. Composition follows
  `forecast_interval_minutes` (default `60`), freezes it in `prepared_message["report_context"]`, adds
  `15-minute values` in the workbook for quarter days, and notes incomplete days.
- Prepared deliveries store durable figure identity (`method_issue`, `today_issue`, `*_version`,
  `*_overlay_revision_ids`, `*_served_minutes`, `*_update_status`) surviving retention trimming; `today_*`
  stay empty without an attachment. While proven unsent, retries and pre-transmit checks compare live state
  to these columns: unchanged figures (including cosmetic incident edits) keep frozen bytes and only drop
  answered, closed or rescheduled prompts (`notification_open_loss_refresh_failed` logs and keeps frozen
  mail), while figure, version, effective overlay or update-status changes rebuild once (keeping frozen
  interval and `Message-ID`; pre-transmit rebuild errors roll back before `transmit_started_at`). Overdue
  retries or later mornings discard the freeze.
- Attempts commit before composing so worker crashes end failed; waiting spends none.
- Deletion cancels waiting mail; the delivery lock defers purge. Restore resumes future slots only.
- Bcc addresses never appear in To or Cc; mismatches skip before sending.
- `pyracast preview_forecast_email` emails the administrator's verified primary address and writes nothing.
