# Returned forecast email

What happens when a receiving server sends a forecast email back. Who receives the email at all
is in [forecast-email.md](forecast-email.md).

## Where

- `src/pyracast/notifications/mail_returns.py` — records a return, or takes a record back.
- `src/pyracast/notifications/unreachable_rule.py` — the rule: told, paused, whole domain or
  refused. `unreachable.py` writes its answer and the administrator's email.
- `src/pyracast/notifications/unreachable_decisions.py` — the administrator's cards and decisions.
- `src/pyracast/notifications/recipients.py` — `mailed_keys`, the one place that leaves a
  paused address out.

## How it works

1. **Recording:** an operator looks the address up in the console, picks the recorded send,
   the kind and the day, and confirms that Google signed the return. Nothing is recorded without a
   send of the last seven days that had the address on it.
2. **State:** one open entry per workspace and address.

   | Returns | State |
   | --- | --- |
   | "no such mailbox" on one day | told: marked, still receives |
   | again for an email of a later day | paused |
   | all recently mailed addresses of a company domain | whole domain: nobody is paused |
   | the server refused our email | refused: marked, still receives, no email to the administrator |

   A full or slow mailbox shows only in the history of its one email.
3. **Decision:** the workspace administrator removes the member, says that they still work here,
   or takes a typed address off the lists. After "still works here" the next return pauses at once.
4. **Email:** the administrator gets at most one a day; it names every address not told before.

## Must hold

- An entry closes only by a decision, a removal, a code typed from that mailbox, or an operator's
  correction with a reason; never by time. Returns of emails sent before the decision open nothing.
- The last recipients of a plant are never paused, and access never ends by itself. Paused
  addresses stay on the list and count towards its limit.
- Scheduling and the check at send time ask the same question, so emails already written drop an
  address paused later. Sign-in codes and other requested emails always go.
- Taking a member off the email lists leaves the card: only removal or "still works here" ends it.
  A changed address keeps it too, because the entry follows the membership.
- If the administrator's own address is gone, nobody in the workspace is told. The console asks us
  to telephone, until the next administrator has decided on the former one.
- Viewers get no mark, card or count, also through the API. Screens and emails say that the other
  server reported the mailbox missing, and never that an email was delivered.
- Every writer holds the workspace lock. A return is deleted with the addresses of its email, a
  closed entry by its own period in `src/pyracast/retention.py`; erasing an account or a workspace
  removes both at once.

## Check

`tests/test_unreachable_addresses.py`, `tests/test_unreachable_mail.py`,
`tests/test_returned_mail_console.py` and `web/tests/unreachable-addresses.spec.ts`.
