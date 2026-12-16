# Forecast email

Who gets a plant's daily forecast email, and when (`src/pyracast/notifications/`).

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
- Each slot gets one delivery, retried and sent at most once
  ([ARCHITECTURE](../ARCHITECTURE.md#background-work)): an attempt that may have gone is never repeated, and
  reaching an inbox is not promised. It is sent only within the slot's plant-local day
  (`src/pyracast/notifications/send_window.py`): after midnight a waiting one is skipped and no attempt is
  retried. Permission, settings and recipients are rechecked at claim and just before transmission.
- A delivery a restored database held open short of transmission, and a slot at or before the cutoff of a
  lifted restore hold, may have gone out from the older database: each is recorded as skipped, "Delivery
  could not be confirmed after recovery", and never sent; such a slot has recipients not known. One already in
  transmission ends uncertain, as any interrupted send ([backups](host-supervision-and-alerting.md#backups)).
- An email first handled more than the dispatcher's heartbeat lag after its preparation deadline, for example
  after downtime, is late: it gets one fixed wait from that moment, never renewed, and says when it was due.
  A retry first handled on time becomes late the same way when it is claimed again that long after its
  deadline. The history's late flag means sent after its time.
- The email waits for the morning forecast, and after the check grid for a final check still in flight, until
  its preparation deadline ([forecast-issuance](forecast-issuance.md)). A late email waits only while the
  morning's job can still publish in time and that forecast is not yet published. No email waits for a
  morning whose local day is over, no wait reaches into the last heartbeat lag of the slot's day, and no wait
  starts a weather request.
- Each composition selects as of its own moment: the issues labelled and issued by then, the morning that makes
  one current and the full outages and outages of unknown effect known; a partial outage is in the issue's
  figures. Totals, hourly rows, Excel headers and number formats follow the plant's `display_units`
  ([plant-details](plant-details.md#display-units)). Only an issue of that moment's morning is current. An
  unknown effect is only said to be left out; how to enter it stays on the Forecast screen, as the email may
  reach addresses outside the workspace. Without the morning forecast it uses the newest issued one or says none
  is available.
- The subject and body, including the fallback, name the plant and workspace. They add the plant
  number only when another plant outside the bin in that workspace shares its shortened subject
  name, ignoring case. The attachment filename and workbook retain both numbers to distinguish
  identically named workspaces.
- Each day describes the assumed state before any full outage and the capacity, limit, meter point
  and history recorded for that issue. The spreadsheet combines identical notes. Different history
  dates keep notes separate. Each kind of open partial loss known at composition gets one
  return reminder, even without a forecast. Recipients
  outside the workspace see no record details. One Outages link requires ordinary sign-in and access.
  Damaged evidence logs a fault and omits the affected text. The context freezes in
  `prepared_message["report_context"]`.
- Prepared content is frozen for retries. A retry that is overdue, or in a later morning than its freeze,
  discards it and composes again.
- An attempt is counted and committed before the email is composed, so an email that kills its worker
  while composing still ends failed instead of coming back forever; only a wait for the morning forecast
  spends none.
- An address placed in Bcc never appears in To or Cc: the composed message is checked against the placement
  before sending, and a mismatch skips the email.
- `pyracast preview_forecast_email` sends the exact scheduled composition to the platform administrator's own
  verified primary address and writes nothing.
