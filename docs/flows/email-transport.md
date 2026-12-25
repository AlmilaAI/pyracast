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

- They leave from a separate mailbox on the same domain with a send-only grant
  (`PYRACAST_OUTREACH_*`, queue `outreach` on `worker`), so its limits or blocks never reach daily forecasts.
  Until all four values are set only drafts exist.
- Each mail goes to one company with recipients in To, Cc and Bcc (at least one To, at most fifteen total;
  our own accounts only in Cc or Bcc, never on unpublished production). Two companies never share a mail.
  Step 1 offers workspace members (administrators first), eligible forecast-email addresses and saved contacts,
  starting from the last mail to that company or its administrators.
- Planning binds the form's digest of text, recipients, roles and sender; any change refuses it. Mails wait
  five minutes; at most ten leave per day, none between 08:00 and 09:45.
- Plant figures come only from `outreach/figures.py`; no typed text may carry figures. Statements and hourly
  tables freeze with the draft. Unpublished output goes only to workspace members across To, Cc and Bcc,
  never as an operator copy.
- Before its transmit marker, the worker rechecks under lock: a stop, refusal, departed or unverified member,
  invalid recipient or incomplete sender returns the mail to draft naming who caused it. After the marker it is
  sent or "not known" and never resent; late server errors return it to draft unless an answer or refusal exists.
  A restore returns planned mails to draft, except [offers](company-offers.md).
- A refusal—one press for a sole visible company recipient (masked, with an "another address" entry), typing
  one's own address otherwise (neutral for hits and misses, never revealing Bcc), or recorded in the console—stops
  outreach to that address across all companies while forecast and account mail continue; console withdrawal
  keeps the row in history and a new press refuses again.
- Outside delivery failures raise no alarm. Refused credentials raise `outreach_mailbox_refused` until a mail
  leaves; a spent daily limit ends that day.
- No workspace screen, export or support visit shows outreach rows; console pages require a passkey. Deleting a
  workspace removes contacts and notes; account erasure deletes unsent mails and contacts and keeps sent mail.
