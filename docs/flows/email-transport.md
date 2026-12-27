# Sending mail

How every mail leaves (`src/pyracast/mail`, `src/pyracast/notifications`, and for company mail `src/pyracast/outreach`).

- One order (`MailTier` in `src/pyracast/notifications/mail_queue.py`) governs worker, broker priority and
  dispatcher: waiting account codes (sign-in, reset, address change), customer forecasts, other personal mail
  (including sign-up codes), customer workspace notices (including invitations), internal forecasts, internal
  notices. A due forecast yields only to one waiting account code; deferred mail stops below the queue
  ceiling so forecasts keep room. Internal invitations and member notices are skipped.
- Requests never send mail: each stores an intent in its transaction and the worker sends it after commit, so
  answers never wait for or reveal delivery. Intents hold allowlisted text; codes stay sealed until end.
- Before sending, the worker re-checks and skips expired or moot mail. Delivery is
  [at most once](../ARCHITECTURE.md#background-work); transient failures retry until limit or deadline
  (`src/pyracast/background/retry_policy.py`), refusals fail at once. Forecasts and purge warnings retry until
  deadline, even after a refused sender, alarming from attempt eight or on a first preparation fault.
- Review and deletion notices check decision, workspace, plant, original administrator and address under lock
  before transmission; a new administrator never inherits them.
- Approvals that reach one administrator in a row leave as one mail: they wait until none has followed for ten
  minutes, at most an hour after the first. Each is checked alone and they share the delivery's outcome.
- Role mail sends only for the latest role change and only if it tells a role the last role mail did not.
- Purge removes identifying details without reopening uncertain sends. Erasure follows the original person.
- [Waiting tasks](company-offers.md) go to active platform administrators 09:45–12:00 on working days only
  when carrying a new line; retention keeps the last mail as memory.
- In the same hours, one mail asks workspace administrators for pending first-[forecast](forecast-email.md)
  steps from the day after approval and again a week later (`step_request.py`). Sent or uncertain counts once.
- The worker caps account-hiding notices ([accounts-and-sign-in.md](accounts-and-sign-in.md)) hourly. Sign-up
  codes share their own cap (60/hour, 300/day) counted from transmitted rows under an advisory lock; reaching
  it skips the mail without changing HTTP answers and writes `mail_budget_reached`.
- `PYRACAST_EMAIL_BACKEND` chooses SMTP, Gmail or debug console; deploy checks require deliverable production
  mail. Gmail uses send scope only as the configured sender.

## Emails to companies

- They use their own mailbox and send-only grant (`PYRACAST_OUTREACH_*`, queue `outreach` on `worker`),
  isolating forecasts from its limits or blocks. Write only to people who asked or agreed; until all four
  settings exist only drafts exist.
- Each mail goes to one company, with recipients in To, Cc and Bcc (at least one To, at most fifteen in all; our
  own accounts only in Cc or Bcc, never on unpublished production). Step 1 offers workspace members
  (administrators first), eligible forecast addresses and saved contacts, starting from the last mail there.
- Planning requires pressing what the page showed (form digest of text, recipients, roles and sender rejects stale
  submits). Mails wait five minutes; at most ten leave daily, none 08:00–09:45.
- Plant figures come only from `outreach/figures.py` on comparable closed months; typed text cannot hold
  figures or accuracy claims. Figures, text and hourly tables freeze with the draft. Private output goes only
  to workspace members across To, Cc and Bcc, never as an operator copy; others get only proven leads.
- Under lock before the transmit marker, stops, refusals, departed or unverified members, invalid recipients or
  an incomplete sender return mail to draft, naming who caused it. Past the marker it ends sent or uncertain (never
  resent); a late refusal returns to draft unless an answer is recorded. Restores return planned mail to draft
  except [offers](company-offers.md).
- Refusals stop company mail from all companies; forecasts and account mail continue. A sole visible recipient
  presses once; with several, each types their own address, and the answer never tells whether it was on the mail.
  The console records and withdraws refusals; the row stays in history.
- Outside address failures do not alarm. Refused credentials raise `outreach_mailbox_refused` until a send
  succeeds; a spent daily limit ends that day on the page.
- Workspace screens, exports and support visits hide these rows; console pages require a passkey. Deleting a
  workspace removes contacts and notes; account erasure deletes contacts and unsent mail, keeping sent mail.

For single-recipient forecast mail, the SMTP relay can offer [RFC 8058](https://www.rfc-editor.org/rfc/rfc8058.html)
one-click unsubscribe. Set `PYRACAST_SMTP_DKIM_LIST_HEADERS=1` after verifying that the relay's valid DKIM
signature covers both unsubscribe headers. Shared messages use the confirmation link in the body.
