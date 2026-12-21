# Forecast email

Daily recipients and timing (`src/pyracast/notifications/`).

## Settings
- Email can be switched on only for a plant approved at its current location; one back in review sends none.
- A save is bound to the schedule revision and member set it was read at, so a stale form cannot bring back
  someone who left. A visible list is saved only if its To and Cc match the preview the administrator saw.
- Placement follows `src/pyracast/notifications/addressing.py`: any Bcc choice, or a conflict, means Bcc.
- A changed setting starts a new effective time; no earlier slot is created. At the save, turning email off
  cancels the plant's open emails and removing a time cancels that time's; one that may already have gone
  stays uncertain. Other changes are rechecked at claim and transmission.
- Only plain ASCII addresses are accepted, and only A to Z is lower-cased: no one knows which spellings a mail
  provider delivers to one mailbox, so each spelling is a separate recipient.
- The console sets one platform-wide recipient limit ([platform-console](platform-console.md)). Lowering it
  deletes no one: a plant over it skips its emails, never sent later, until its list fits.

## Sending
- Internal workspace recipients must also be active platform administrators with a unique verified
  primary address; both checks narrow the list before sending without redirection.
- Each slot gets one delivery, retried and sent at most once
  ([ARCHITECTURE](../ARCHITECTURE.md#background-work)): an attempt that may have gone is never repeated, and
  reaching an inbox is not promised. It is sent only within the slot's plant-local day
  (`src/pyracast/notifications/send_window.py`): after midnight a waiting one is skipped and no attempt is
  retried. Permission, settings and recipients are rechecked at claim and just before transmission.
- Deliveries held open short of transmission by a restored database, and slots at or before a lifted
  restore hold's cutoff, may have already left: each is skipped as "Delivery could not be confirmed
  after recovery" with unknown recipients. Already-transmitting sends end uncertain
  ([backups](host-supervision-and-alerting.md#backups)).
- An email first handled over one heartbeat lag past its preparation deadline (e.g. after downtime)
  is late: it gets one fixed, non-renewed wait and notes when it was due. Retries handled late behave
  identically. History's late flag marks sends after their scheduled time.
- Email waits for the morning forecast, and after the check grid for an in-flight final check, until
  its preparation deadline ([forecast-issuance](forecast-issuance.md)). Late emails wait only while
  that morning job can publish in time and has not yet published. Waits never cross the morning's
  local day, enter the day's last heartbeat lag, or start weather requests.
- Each composition selects as of its own moment: issues published by then, the morning making one current,
  and known full or unknown-effect outages (partial outages are already in the issue). Totals, interval rows,
  Excel headers and formats follow `display_units` ([plant-details](plant-details.md#display-units)) and round
  half away from zero from exact decimals. Only that morning's issue is current. Unknown effects are noted as
  excluded without edit instructions, since external recipients may read the mail. Without a morning forecast
  it uses the newest issued one or states none is available.
- Subject and body, including fallback, name plant and workspace. They add the plant number only
  for duplicate shortened subject names within the workspace, ignoring case and binned plants.
  Attachment filenames and workbooks retain both numbers to distinguish identically named workspaces.
- Each day states the assumed state before full outages and the issue's recorded capacity, limit,
  meter point and history; spreadsheets combine identical notes and split differing history dates.
  Each active open partial loss whose question is not resting gets one record-true prompt (even
  without a forecast), without titles, notes or station numbers, and one sign-in Outages link.
  Damaged evidence logs a fault and omits affected text; other non-database open-loss failures on
  first preparation log `notification_open_loss_prompt_failed` and omit prompts and link.
  Composition follows `forecast_interval_minutes` (default `60`), freezes it in
  `prepared_message["report_context"]`, adds `15-minute values` for quarter days with a matching
  attachment line, and notes incomplete days.
- Prepared content freezes for retries. Retry refresh only drops questions answered or closed since
  the freeze, keeping frozen subject, footer, due line and attachment; any non-database failure logs
  `notification_open_loss_refresh_failed` and sends the frozen mail unchanged. An overdue retry, or
  one in a later morning, discards the freeze and composes again.
- An attempt is counted and committed before the email is composed, so an email that kills its worker
  while composing still ends failed instead of coming back forever; only a wait for the morning forecast
  spends none.
- Deletion cancels waiting mail. The sender's delivery lock defers purge, preserving late
  results. Restore resumes future slots only.
- An address placed in Bcc never appears in To or Cc: the composed message is checked against the placement
  before sending, and a mismatch skips the email.
- `pyracast preview_forecast_email` sends the exact scheduled composition to the platform administrator's own
  verified primary address and writes nothing.
