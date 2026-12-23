# Sending mail

How every mail leaves the system; the code is in `src/pyracast/mail` and `src/pyracast/notifications`.

- Personal security mail precedes workspace notices, then forecast emails. A queued reminder can
  give its turn to one urgent message. Each worker invocation attempts at most one exchange.
  Internal invitations and member notices cannot satisfy both membership and platform authority
  and are skipped. Account security mail remains independent.
- A request never sends mail: it stores an intent in its own transaction, allauth's mail included, and the
  notifications worker sends it after the commit, so an answer never waits for or reveals delivery. An
  intent keeps only allowlisted text; a code is stored sealed and erased when the intent ends.
- Just before sending, the worker checks the intent again and skips a mail that expired or no longer applies.
  Mail goes out [at most once](../ARCHITECTURE.md#background-work); a transient non-send retries with backoff
  until its attempt limit or deadline (`src/pyracast/background/retry_policy.py`); a refusal fails at once.
  Forecast emails and the warning before a purge are tried until their deadline, also after a refused sender
  account; they raise the alarm for failed mail from the eighth attempt, or from the first fault of our own
  while a forecast email is prepared.
- A review or deletion notice names the decision or deletion, workspace, plant if present, original
  administrator and address. The worker locks the account, workspace, location, plant and notice before
  recording transmission. It requires the same active administrator and verified address, a current
  decision or deletion and the same deadline. Later decisions supersede earlier ones even at the same
  instant. A rename uses the current name. Reassigning the role never forwards a notice.
- A role mail goes out only for the person's latest role change in the workspace, and only if it tells a role
  the last role mail did not. After a change and its reversal neither person hears of an unsent change.
- Purge removes identifying details without reopening an uncertain send. Account erasure follows the
  original person even if another person now holds the address.
- A database rollback leaves sender locks in place. Even an interrupted attempt to take them needs
  cleanup. If the worker cannot confirm every release, it closes the session.
- The worker caps the notices that keep answers from revealing accounts
  ([accounts-and-sign-in.md](accounts-and-sign-in.md)) per hour and skips the rest.
- `PYRACAST_EMAIL_BACKEND` chooses SMTP, Gmail or, in debug only, the console; the deployment check refuses
  production mail that cannot deliver. Gmail sends only as the configured sender, with the send scope alone.
