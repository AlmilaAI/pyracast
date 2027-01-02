# Returned forecast email

What happens when a server sends a forecast email back. Who receives the email is in
[forecast-email.md](forecast-email.md).

## Where

- `src/pyracast/notifications/mail_returns.py` — records a return, or takes a record back.
- `src/pyracast/notifications/unreachable_rule.py` — the rule: told, paused, whole domain or
  refused. `unreachable.py` writes its answer and the administrator's email.
- `src/pyracast/notifications/unreachable_decisions.py` — the administrator's cards and decisions.
- `src/pyracast/notifications/recipients.py` — `narrow_recipients`, leaves paused
  addresses out.

## How it works

1. **Recording:** an operator looks the address up in the console, picks the recorded send of the
   last seven days, the kind and the day, and confirms that Google signed the return.
2. **State:** one open entry per workspace and address.

   | Returns | State |
   | --- | --- |
   | "no such mailbox" on one day | told: marked, still receives |
   | again for an email of a later day | paused |
   | all recently mailed addresses of a company domain | whole domain: nobody is paused |
   | the server refused our email | refused: marked, still receives, no email to the administrator |

   A full or slow mailbox shows only in the history of its one email.
3. **Decision:** the workspace administrator removes the member, says that they still work here,
   or takes a typed address off the lists. After "still works here" the next return pauses.
4. **Email:** the administrator gets at most one a day; it names every address not told before.

## Must hold

- No forecast is lost to a pause. Emails are written for the whole list; only the locked transmit
  marker leaves paused addresses out, and never the last ones. An update goes back to everybody
  the first email was written for. Sign-in codes and requested emails always go.
- An entry closes by a decision, a removal, a code typed from that mailbox, or an operator's
  correction with a reason. Returns of emails sent before the last decision change nothing.
- An address on no list that no member uses leaves with the last of its returned emails.
- Access never ends by itself. Paused addresses count towards the limit.
- Taking a member off the email lists leaves the card: only removal or "still works here" ends it.
  The entry follows its member through a change of address; a typed address that joins gets one.
- If the administrator's mailbox is missing, nobody in the workspace is told. The console asks us
  to telephone, until the next administrator has decided on the former one. Whom to call stands
  only on the page behind the passkey.
- Viewers get no mark, card or count, also through the API. Screens and emails say that the other
  server reported the address missing, and never that an email was delivered.
- Every writer holds the workspace lock. Returns leave with the addresses of their email, closed
  entries by `src/pyracast/retention.py`, both with their account or workspace.

## Check

`tests/test_paused_forecast_mail.py`, `tests/test_unreachable_addresses.py`,
`tests/test_unreachable_mail.py`, `tests/test_returned_mail_console.py` and
`web/tests/unreachable-addresses.spec.ts`.
