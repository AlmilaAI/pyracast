# Sending mail

How every mail leaves the system; the code is in `src/pyracast/mail`, `src/pyracast/notifications` and, for the
mail a platform administrator writes to a company, `src/pyracast/outreach`.

- Personal security mail precedes workspace notices, then forecast emails. A queued reminder can
  give its turn to one urgent message.
  Internal invitations and member notices cannot satisfy both membership and platform authority
  and are skipped.
- A request never sends mail: it stores an intent in its own transaction, and the
  notifications worker sends it after the commit, so an answer never waits for or reveals delivery. An
  intent keeps only allowlisted text; a code is stored sealed and erased when the intent ends.
- Just before sending, the worker checks the intent again and skips a mail that expired or no longer applies.
  Mail goes out [at most once](../ARCHITECTURE.md#background-work); a transient non-send retries with backoff
  until its attempt limit or deadline (`src/pyracast/background/retry_policy.py`); a refusal fails at once.
  Forecast emails and the warning before a purge are tried until their deadline, also after a refused sender
  account; they raise the alarm for failed mail from the eighth attempt, or from the first fault of our own
  while a forecast email is prepared.
- A review or deletion notice names the decision or deletion, workspace, plant if present, original
  administrator and address; before transmission all must still hold, under lock. A new administrator
  never inherits a notice.
- A role mail goes out only for the person's latest role change in the workspace, and only if it tells a role
  the last role mail did not.
- Purge removes identifying details without reopening an uncertain send. Account erasure follows the
  original person even if another person now holds the address.
- What [waits for us](company-offers.md) goes to the active platform administrators between 09:45 and 12:00 on a working
  day, only with a line that their last such mail did not hold. That mail is the only memory, so retention keeps it.
- In the same hours one mail asks workspace administrators for the steps their plants' first
  [forecast emails](forecast-email.md) wait for, from the day after approval and once more a week later
  (`step_request.py`). A mail counts once it left or may have; no save or retry clears that.
- The worker caps the notices that keep answers from revealing accounts
  ([accounts-and-sign-in.md](accounts-and-sign-in.md)) per hour and skips the rest.
- `PYRACAST_EMAIL_BACKEND` chooses SMTP, Gmail or, in debug only, the console; the deployment check refuses
  production mail that cannot deliver. Gmail sends only as the configured sender, with the send scope alone.

## Emails to companies

- They leave from a mailbox of their own on the same domain, with a send-only grant of its own
  (`PYRACAST_OUTREACH_*`, queue `outreach` on `worker`), so neither a slow server nor that mailbox's limit or
  block reaches the daily forecast. A bad reputation of the whole domain would: write to nobody who did not ask
  or agree. Until all four values are set only drafts exist.
- A mail is planned only by a press on what the page showed: the form carries a digest of text, people and
  sender, and a changed mail refuses it. It waits five minutes, at most ten leave on a day, none between
  08:00 and 09:45.
- A figure about a plant comes only from `outreach/figures.py`, which decides whether a closed month may be
  compared; no typed text may hold one or say who was closer. Figures, sentences and the hourly table are frozen
  with the draft. Output nobody else can read goes only to members of the plant's workspace, not even as a copy to
  the operator; others get only a proven lead.
- The worker checks again under lock before its transmit marker: a stop, a refusal, a member who left or
  whose address is not verified, one of our own addresses or an incomplete sender returns the mail to its draft
  with the reason. After the marker it is sent, or "not known" and never sent again; a failure that the server tells
  late returns it to its draft unless an answer is recorded. A restore returns every planned
  mail to its draft, except an [offer](company-offers.md).
- An address that refused, by the link in the mail or recorded in the console, gets none of these mails from any
  company; its daily forecast and account mail go on.
- An outside address that fails raises no alarm. A refused credential raises `outreach_mailbox_refused` until a
  mail leaves; a spent daily limit ends that day and the page says so.
- No workspace screen, export or support visit shows these rows; the console pages open only with a passkey. A
  deleted workspace loses contacts and notes. Account erasure deletes a person's contacts and
  unsent mails and keeps what was sent.
