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
- Each composition selects as of its own moment: the issues labelled and issued by then, the morning that makes
  one current and the full outages and outages of unknown effect known; a partial outage is in the issue's
  figures. Totals, hourly rows, Excel headers and number formats follow the plant's `display_units`
  ([plant-details](plant-details.md#display-units)), and both email totals and attached workbook cells round
  half away from zero from the exact decimal value so mail, workbook, screens and downloads agree. Only an issue of that moment's morning is current. An
  unknown effect is only said to be left out; how to enter it stays on the Forecast screen, as the email may
  reach addresses outside the workspace. Without the morning forecast it uses the newest issued one or says none
  is available.
- Subject and body, including fallback, name plant and workspace. They add the plant number only
  for duplicate shortened subject names within the workspace, ignoring case and binned plants.
  Attachment filenames and workbooks retain both numbers to distinguish identically named workspaces.
- Each day describes the assumed state before full outages and the issue's recorded capacity,
  limit, meter point and history. Spreadsheets combine identical notes but separate different
  history dates. Each open partial loss type known at composition gets one return reminder,
  even without a forecast. External recipients see no record details. One Outages link requires
  ordinary sign-in and access. Damaged evidence logs a fault and omits affected text. Composition and
  workbooks take a delivery interval (60 minutes today), fall back to 60 when `"15"` is absent, and freeze
  the interval in `prepared_message["report_context"]`.
- Prepared content is frozen for retries. A retry that is overdue, or in a later morning than its freeze,
  discards it and composes again.
- An attempt is counted and committed before the email is composed, so an email that kills its worker
  while composing still ends failed instead of coming back forever; only a wait for the morning forecast
  spends none.
- Deletion cancels waiting mail. The sender's delivery lock defers purge, preserving late
  results. Restore resumes future slots only.
- An address placed in Bcc never appears in To or Cc: the composed message is checked against the placement
  before sending, and a mismatch skips the email.
- `pyracast preview_forecast_email` sends the exact scheduled composition to the platform administrator's own
  verified primary address and writes nothing.
