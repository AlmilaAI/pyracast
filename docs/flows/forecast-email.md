# Forecast email

Daily recipients and timing (`src/pyracast/notifications/`).

## Settings
- Only plants approved at their current location can send. Saves bind to schedule revision and member
  set so stale forms cannot restore removed members. Visible lists require the previewed To and Cc.
  In `src/pyracast/notifications/addressing.py`, any Bcc choice or conflict means Bcc. Plain ASCII
  addresses compare by lowercase spelling. Plants over the shared limit skip until the list fits.
- Settings take effect without backfill. Removing a time cancels its regular slots. Disabling email
  cancels all open mail. Uncertain sends stay uncertain. Claim and handoff recheck approval, recipients
  and the [console](platform-console.md) limit. Internal recipients need an active platform administrator
  account with a unique verified primary address. Checks only narrow recipients.

## Updated forecasts
- After a confirmed regular email for tomorrow, compare tomorrow's figure in force with the latest
  confirmed email for that day. A complete forecast always replaces an unavailable or incomplete
  notice. An incomplete forecast never replaces a sent one.
- Against a complete forecast, a change must affect the displayed value and reach 3% daily or exceed
  8% in a common complete daylight hour outside stops and unknown effects. Compare exact decimal
  energies including moves from zero, summing four quarters per hour. Adding, changing or removing
  a full stop or unknown effect within tomorrow independently qualifies, even at night. Ignore
  cosmetic edits and stop when the change reverts. Suspended updates do not count as overdue
  during dispatcher downtime.
- Allow one replacement per location revision before bids and one from 12:30 before plan submission. Use Turkish market
  time in `src/pyracast/plants/plan_source.py`. Transmission must start by 12:25 or 15:25 inclusive.
  Wait 15 minutes from the last relevant record change, independent of replay speed. Clamp dispatch
  to one minute before cutoff. A change later than that, even 30 seconds before cutoff, cannot
  create, reopen or redirect a send. Reassess at the next deadline.
- Wait for an eligible regular slot until that last dispatch minute. Cancellation or failure releases
  the update. A covering send or reversion suspends it until another change. Serialize handoffs,
  wait for unresolved sends and block ambiguous replacements. Recheck stored identities before
  transmission. Deferrals never refund attempts. Send only to still-authorized original recipients,
  hiding placement conflicts. Name the replaced email, repeat the full forecast and suffix the
  workbook with the intended clock. Never substitute a plain notice.
- Recovery suppresses windows starting by the restore cutoff. Operators can inspect deadlines,
  predecessors and decisions per plant without resend controls. Customer history omits policy
  skips and suspended updates. Updates have no late flag. Only genuine misses raise missed-mail alarms.

## Sending
- One delivery per slot stays within the plant-local day. Attempts commit before composition.
  Waiting spends no attempts. Transmission starts before local midnight.
  [Uncertain sends](../ARCHITECTURE.md#background-work) never repeat. Archive mail and regular slots
  through the [restore cutoff](host-supervision-and-alerting.md#backups) skip unless already transmitting.
  Deletion cancels waiting mail and a sender defers purge. Restore resumes future slots only.
- Late regular handling allows one fixed wait and notes the due time. Lag after waiting for an
  update never renews grace. Within the preparation window, wait for the morning job and viable
  [forecast updates](forecast-issuance.md) on selected days, including on prepared retries except
  plain notices. Never initiate weather requests. Regular waits end before the final heartbeat lag.
  A failed status read logs a fault and drops only the affected status. It never hides figures.
- Use Forecast's live issued figures at the current location and basis, committed versions and
  known overlays. Keep plant and workspace names, [display units](plant-details.md#display-units)
  and rounding consistent across formats. Show tomorrow first, including stopped hours as zero.
  Exclude zero shoulders outside Forecast's displayed range. Repeated clocks carry offsets. Keep
  hourly rows in the body, even for plants receiving quarters in the workbook. Freeze the interval.
  Round half away from zero. Use the plant number to distinguish duplicate shortened workspace names.
  The hidden preheader carries tomorrow's total.
- Only the morning issue is current. Note stale, incomplete, updating or failed figures. When production
  is behind, both emails repeat Forecast's latest usable production warning without an import link.
  Open partial losses can prompt a counted-state question with an Outages link and the expected
  return day when reached. Never include titles, notes or station numbers. Omit damaged prompts.
- Stored figure identities survive rendered-mail trimming. Unsent retries keep frozen bytes and drop
  answered prompts. Changed figures or status rebuild with the frozen interval and `Message-ID`.
  A pre-transmit rebuild failure rolls back before the transmission marker. Overdue retries and
  later mornings discard the freeze. Address mismatches stop transmission.
- `pyracast preview_forecast_email` emails the administrator's verified primary address and writes nothing.
