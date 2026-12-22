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
- After a confirmed regular email for tomorrow, compare tomorrow's figure with the latest confirmed
  email for that day. Complete forecasts always replace unavailable or incomplete notices; incomplete
  forecasts never replace sent ones.
- Against a complete forecast, a change must alter the displayed value by at least 3% daily or over
  8% in a common complete daylight hour outside stops and unknown effects (exact decimal energies,
  including from zero, summing four quarters per hour). Adding, changing or removing a full stop or
  unknown effect overlapping tomorrow independently qualifies, even at night. Ignore cosmetic edits
  and stop on reversion. Suspended updates never count as overdue during downtime.
- Allow one replacement per location revision before bids and one from 12:30 before plan submission
  in Turkish market time (`src/pyracast/plants/plan_source.py`), starting transmission by 12:25 or
  15:25 inclusive. Wait 15 minutes from the last relevant record change regardless of replay speed,
  clamped to one minute before cutoff. Later changes cannot create, reopen or redirect a send;
  reassess at the next deadline.
- Wait for an eligible regular slot until that last dispatch minute; cancellation or failure releases
  the update. Covering sends or reversions suspend it until another change. A complete regular email
  prepared after the change and starting transmission by cutoff settles the gate as covered even when
  confirmed past cutoff. Serialize handoffs, wait for unresolved sends, block ambiguous replacements,
  recheck identities before transmission and never refund attempts. Send only to still-authorized
  original recipients, hiding placement conflicts. Name the replaced email, repeat the full forecast,
  suffix the workbook with the intended clock and never substitute a plain notice.
- No update goes out for a gate that came due while the plant was suspended. Lock contention retries
  next cycle without back-off; other sweep failures retry before last safe dispatch when possible.
  Closed gates are not re-evaluated once settled or when no row is open.
- Recovery suppresses windows starting by the restore cutoff. Operators inspect deadlines,
  predecessors and decisions per plant without resend controls. Customer history omits policy
  skips and suspended updates. Updates have no late flag. Only genuine misses raise missed-mail alarms.

## Sending
- One delivery per slot stays within the plant-local day. Attempts commit before composition; waiting
  spends none. Transmission starts before local midnight.
  [Uncertain sends](../ARCHITECTURE.md#background-work) never repeat. Archive mail and regular slots
  through the [restore cutoff](host-supervision-and-alerting.md#backups) skip unless transmitting.
  Deletion cancels waiting mail and senders defer purge. Restore resumes future slots only.
- Late regular handling allows one fixed wait and notes the due time; lag after waiting for an
  update never renews grace. Within the preparation window, wait for the morning job and viable
  [forecast updates](forecast-issuance.md) on selected days, including prepared retries except
  plain notices, ending before final heartbeat lag and never initiating weather requests.
  Failed status reads log a fault and drop only that status, never hiding figures.
- Use Forecast's live issued figures at the current location and basis, committed versions and
  known overlays. Keep names, [display units](plant-details.md#display-units) and half-away-from-zero
  rounding consistent across formats. Show tomorrow first, stopped hours as zero and incomplete hours
  in range as "—", naming a stop that has not begun as planned, excluding zero shoulders outside
  Forecast's range. Name an unknown effect beside a full stop. Repeated clocks carry offsets.
  Body tables stay hourly when workbooks carry quarters; freeze the interval. Distinguish
  duplicate shortened workspace names with the plant number. Preheaders carry tomorrow's total.
- Only the morning issue is current; note stale, incomplete, updating or failed figures. When
  production is behind, both emails repeat Forecast's latest usable production warning without an
  import link; a failed production read logs a fault and omits the warning without delaying the email.
  Open partial losses prompt a counted-state question with an Outages link and expected return day
  when reached, without titles, notes or station numbers; omit damaged prompts.
- Stored figure identities survive rendered-mail trimming. Unsent retries keep frozen bytes and drop
  answered prompts. Changed figures or status rebuild with the frozen interval and `Message-ID`.
  A pre-transmit rebuild failure rolls back before the transmission marker. Overdue retries and
  later mornings discard the freeze. Address mismatches stop transmission.
- `pyracast preview_forecast_email` emails the administrator's verified primary address and writes nothing.
