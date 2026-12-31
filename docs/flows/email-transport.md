# Sending mail

How transactional, forecast and company outreach emails queue, prioritize and send.
Shared at-most-once rules live in [ARCHITECTURE.md](../ARCHITECTURE.md#background-work).

## Where

- `src/pyracast/mail/`, `src/pyracast/notifications/` — `mail_queue.py` (`MailTier`),
  `outbox.py`, `step_request.py`; `src/pyracast/background/retry_policy.py`.
- `src/pyracast/outreach/` — `queue.py`, `figures.py`, `sales_packs.py`, `pack_evidence.py`,
  `pack_guardrails.py`, `call_records.py`; `src/pyracast/contact_details.py`.

## How it works

1. **Intents and priority:** HTTP requests never send mail; they store allowlisted intents in
   their transaction and workers send post-commit (codes stay sealed until completion).
   `MailTier` orders worker, broker and dispatcher: waiting account codes, customer forecasts,
   other personal mail (incl. sign-up codes), customer workspace notices (incl. invitations),
   internal forecasts, internal notices (internal invitations and member notices are skipped).
   Deferred mail stops below the queue ceiling so forecasts keep room.
2. **Batching and reminders:** consecutive approvals for one administrator batch into one mail
   after a quiet window; role mail sends only for the newest role change carrying a new role.
   Working-day morning windows send [waiting tasks](company-offers.md) to platform admins (when
   carrying a new line) and pending first-forecast nudges (`step_request.py`) to workspace
   admins.
3. **Company outreach (`PYRACAST_OUTREACH_*`, queue `outreach`):** uses its own mailbox and
   send-only grant so outreach limits or blocks never affect forecasts (without all four
   settings, only drafts exist). Plant figures come exclusively from `outreach/figures.py` on
   comparable closed months (frozen with the draft); sales packs assemble via `sales_packs.py`,
   `pack_evidence.py` and `pack_guardrails.py`. Proof packs retain their 2026 and 2027
   notification-year limit when the shared settlement calendar expands.

## Must hold

- **Pre-send rechecks and retries:** workers skip expired/moot mail before sending. Refusals
  fail immediately; transient failures retry per `retry_policy.py`. Forecasts and purge
  warnings retry until deadline even after a refused sender. Review and deletion notices
  recheck decision, workspace, plant, original admin and address under lock — a new admin
  never inherits them.
- **Abuse budgets (`notifications/outbox.py`):** account-hiding notices share an hourly cap;
  sign-up codes have separate hourly and daily caps counted under advisory lock, skipping
  silently on exhaustion and logging `mail_budget_reached`.
- **Outreach privacy and guards (`outreach/queue.py`):** planning verifies the page form
  digest; private output goes only to workspace members across To/Cc/Bcc (never operator
  copies; others see proven leads only). Pre-transmit checks return invalid/refused/departed
  recipients to draft; after the transmit marker, outreach ends sent or uncertain (never
  resent), returning to draft only on proof of definite non-delivery or a late refusal without
  recorded answer. Restores return planned outreach to draft except [offers](company-offers.md)
  and leave outreach with a transmit marker uncertain. Refusals, here or in
  [İYS](commercial-message-register.md), block company mail across all companies without
  affecting forecast or account mail. Workspace screens, exports and support
  visits hide outreach rows; deleting a workspace cascades contacts, notes and
  `WorkspaceCallRecord` (`call_records.py`); account erasure removes contacts and unsent mail
  while keeping sent mail.
- **Backends and RFC 8058:** `PYRACAST_EMAIL_BACKEND` selects SMTP, Gmail (send scope only)
  or debug console. Enable `PYRACAST_SMTP_DKIM_LIST_HEADERS=1` for single-recipient one-click
  unsubscribe only after verifying the relay's DKIM signature covers both headers.
