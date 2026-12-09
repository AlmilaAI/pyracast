# Forecast email

Who gets a plant's daily forecast email, and when (`src/pyracast/notifications/`).

## Settings
- Email can be switched on only for a plant approved at its current location; one back in review sends none.
- A save is bound to the schedule revision and member set it was read at, so a stale form cannot bring back
  someone who left. A visible list is saved only if its To and Cc match the preview the administrator saw.
- Placement follows `src/pyracast/notifications/addressing.py`: any Bcc choice, or a conflict, means Bcc.
- A changed setting starts a new effective time; no earlier slot is created, and queued emails are rechecked.
- Only plain ASCII addresses are accepted, and only A to Z is lower-cased: no one knows which spellings a mail
  provider delivers to one mailbox, so each spelling is a separate recipient.
- The console sets one platform-wide recipient limit ([platform-console](platform-console.md)). Lowering it
  deletes no one: a plant over it skips its emails, never sent later, until its list fits.

## Sending
- Each slot gets one delivery, retried and sent at most once
  ([ARCHITECTURE](../ARCHITECTURE.md#background-work)); transmission never starts later than the send
  window of `src/pyracast/notifications/send_window.py` allows. Permission, settings and recipients are
  rechecked at claim and just before transmission.
- The email waits for the morning forecast, and after the check grid for a final check still in flight, until
  its preparation deadline, then uses the newest issued one or says none is available
  ([forecast-issuance](forecast-issuance.md)). Only an issue labelled at or before the send slot and issued
  by both preparation and its deadline is selected. Prepared content is frozen for retries.
- An attempt is counted and committed before the email is composed, so an email that kills its worker
  while composing still ends failed instead of coming back forever; only a wait for the morning forecast
  spends none.
- An address placed in Bcc never appears in To or Cc: the composed message is checked against the placement
  before sending, and a mismatch skips the email.
- `pyracast preview_forecast_email` sends the exact scheduled composition to the platform administrator's own
  verified primary address and writes nothing.
