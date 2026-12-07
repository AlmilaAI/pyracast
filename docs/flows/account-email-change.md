# Change the account email and verify it by code

A signed-in user opens "Change email" in account settings, submits a new address and enters the code mailed to it. The pending change lives in the user's session. Successful confirmation replaces the verified primary, updates `auth_user.email`, queues a notice and ends the user's other sessions. It also updates matching forecast destinations in the user's current workspaces. Identity, forecast changes and mail intents commit together.

## Entry points

- Screen: `web/src/features/account/email-change.tsx` `EmailChange`, mounted by `account-settings.tsx` `AccountSettings` on `/app/account/` for every signed-in role. It seeds its step from `GET account/email`, asks the shared prompt on a 401 and resumes the request (`step-up-reauthentication`), and offers resend and "Use another address" (DELETE of the pending address). The new or resumed code step tells customers that matching addresses on their workspaces' forecast email lists change on confirmation. The platform account flag hides this hint during ordinary use and support visits.
- `GET|POST|DELETE /api/auth/browser/v1/account/email` -> `pyracast.accounts.headless.ManageEmailView`, routed in `accounts/auth_urls.py`; PUT and PATCH answer 405. POST starts a change, DELETE removes an address or aborts the pending one.
- `POST .../auth/email/verify` uses `headless.VerifyEmailView`. Inside its transaction, `api.email_verification.complete_email_verification` coordinates account verification and forecast list changes. `POST .../auth/email/verify/resend` uses `headless.ResendEmailVerificationCodeView`. Both routes are shared with `company-signup`.

## Sequence

```mermaid
sequenceDiagram
    actor U as User
    participant W as EmailChange
    participant M as ManageEmailView
    participant V as VerifyEmailView
    participant D as PostgreSQL
    participant X as Mail worker
    W->>M: "GET account/email"
    M-->>W: "200 addresses, a pending one opens the code step"
    U->>W: new address
    W->>M: "POST account/email"
    alt "request_email_change budget spent"
        M-->>W: "429 before validation and any lock"
    else "no confirmation, or authority record stale"
        M-->>W: "401 naming the factor, UI prompts and replays"
    else "accepted"
        M->>D: "BEGIN, lock account rows, validate, pending code into session"
        M->>D: "mail intent, session saved, COMMIT"
        D-->>X: "code mailed to the NEW address"
        M-->>W: 200
    end
    U->>W: code
    W->>V: "POST auth/email/verify"
    alt "no pending process, other session or credential state changed"
        V-->>W: 409
    else "wrong code or address verified by another account"
        V->>D: "count failed attempt in session"
        V-->>W: "400 incorrect_code or email_taken"
    else "right code"
        V->>D: "BEGIN, claim a persisted pending address, lock account rows and check authority"
        V->>D: "read verified primary, lock membership workspaces and plants for a potential replacement"
        V->>D: "verify the new address, end other sessions and write notice intent"
        V->>D: "verify the persisted replacement, update forecast destinations and queued candidates, COMMIT"
        D-->>X: "account change notice mailed"
        V-->>W: 200
    end
```

## Data

| Table | R/W | What |
| --- | --- | --- |
| `django_session` | R/W | Pending process `account_email_verification_code` (email, code, time, failed attempts) stamped with the account's credential state; the authority record; the user's other sessions are deleted at confirmation |
| `account_emailaddress` | R/W | Duplicate checks; at confirmation the new row is inserted primary and verified and old rows are deleted; DELETE removes a stored secondary |
| `auth_user` | R/W | Locked with the account's other rows; `email` rewritten at confirmation |
| `usersessions_usersession` | R/W | Rows of all other sessions of the user are deleted |
| `pyracast_authentication_cache` (`auth_cache` database) | R/W | Counters for `request_email_change` and `confirm_email` |
| `notifications_outboundmail` | W | The code mail and the account change notice |
| `accounts_membership`, `accounts_tenant`, `regions_region` | R | Current workspace scope and writer serialization, including paused schedules and plants in trash |
| `notifications_reminderschedule`, `notifications_reminderrecipient`, `notifications_reminderrecipienttie` | R/W | Matching typed destinations follow the verified primary. A changed schedule advances its revision once. |
| `notifications_notificationdelivery` | R | Open delivery status and the transmit marker for the old candidate |
| `notifications_deliveryrecipient` | R/W | Open slots withdraw the old candidate if its authorization ends. The transmit marker determines whether the recorded row is deleted or retained and revoked. |
| `regions_auditevent` | W | One address-free settings event per changed schedule, recorded with the confirming account as actor |

## Authorization

- Session cookie plus CSRF header, enforced by `CsrfViewMiddleware` before the view (403 `csrf_failed`). Anonymous GET and DELETE answer 401; an anonymous POST without a sign-up stage answers 409.
- Confirmation (300 s, strongest factor only; login does not count): `authorize_credential_write` runs first in the POST's `handle_input`, in `credential_write` for DELETE and when a signed-in session completes its own change at `auth/email/verify`; it answers the step-up 401 when the session's authority record differs from the locked credential state and 400 `session_ended` when the session is gone. The code stays pending through a confirmation.
- The code is valid only in the session that requested it (`EmailVerificationProcess.resume`); another browser gets 409.
- No role check: any signed-in user, staff included, may change the email.
- Uniqueness: partial unique constraint `unique_verified_email`, mapped to `email_taken` by `AccountAdapter.confirm_email`.

## Failure paths

| Condition | Result |
| --- | --- |
| Address that is not plain (`AddEmailInput.clean_email`, `accounts.addresses.plain_address`: "Enter a valid email address."), longer than 254 characters or already on this account | 400 with `fields.email`; no code is mailed |
| Address belongs to another account | 200 (enumeration prevention) and a code is mailed to it; at verify 400 `email_taken` only if the other account holds it verified, otherwise the change succeeds |
| No confirmation, or the account's credentials changed since the session's last | 401; the shared prompt opens and the request resumes |
| Session expired while sending | 409 (anonymous POST) |
| Budget spent (`request_email_change`: 3 per 10 minutes and 10 per day per account, 20 per hour per IP; `confirm_email`, see Rules), or the session's lock busy for 5 s | 429 (`session_busy` for the lock); a spent `request_email_change` budget answers before input validation and any lock |
| Verify or resend without pending process, after 600 s, after abort, from another session, after the account's credentials changed, or for an address already verified on this account | 409; the UI restarts from the address |
| Wrong code | 400 `incorrect_code`; the third failure deletes the pending process |
| Fourth resend, or a resend within a minute of the last code | 409, or 429 |
| Session ended meanwhile (send, resend or verify) | 400 `session_ended`; no code is queued and no line written. A session row that cannot be locked in time answers 503 `busy` |
| Mail cannot be delivered | The worker retries the stored intent; the request answers as on success (`account-mail-notifications`) |
| A forecast write or audit fails during confirmation | The transaction rolls back the identity, forecast updates, session revocation and notice intent |

## Rules and invariants

- The session advisory lock covers the request. Completion claims an existing pending address, checks the credential stamp with the account's addresses, provider identities, user row and authenticators locked, then checks the session's authority. For a possible replacement it locks current membership workspaces and then their plants in primary-key order. Those locks use `FOR NO KEY UPDATE` and precede the adapter's stronger user-row lock so a waiting confirmation still permits another session's settings save to reference the account. Confirmation bypasses the global recipient-limit row.
- Forecast replacement uses the process account's verified primary from before completion. After completion it requires the confirmed row to persist as that account's verified primary and login address, with a different forecast key and no surviving row for the old key. First verification has no former verified primary. Platform accounts and nonmembers have no workspace scope.
- Matching uses the forecast address key and spans all schedules in the account's current workspaces. Paused schedules and plants in trash are included. The settings revision invalidates an older draft. A queued slot keeps its original candidate set and can lose the old address before handoff. Newly scheduled slots use the updated list. See [reminder-configuration](reminder-configuration.md) and [reminder-delivery](reminder-delivery.md).
- A pending change rests on the account's credential state as read under lock when it started and ends on any change of it, rechecked at confirmation. The request locks the account's rows before it validates the new address, so a change started meanwhile waits and then ends the code.
- `ACCOUNT_CHANGE_EMAIL=True`: confirmation replaces the old address; the notice and the `sessions_revoked` line leave with the commit, so a rolled-back confirmation sends none.
- Verification and password reset require codes (`accounts.E007`). Email changes require `ACCOUNT_CHANGE_EMAIL=True` (`accounts.E008`).
- Code policy: 600 s lifetime, 3 attempts, up to three resends (each invalidates the older code), one code per target address per minute and six per hour across all users (`ACCOUNT_RATE_LIMITS["confirm_email"]`). A new POST replaces the pending process and its code. A pending address cannot sign in or recover.

## Tests

- `tests/test_plain_addresses.py` (plain-address validation), `tests/test_auth_lifecycle.py` (reauthentication, notice, concurrent confirmations), `tests/test_account_email_confirmation.py` (lock order), `tests/test_account_endpoints.py`, and `tests/test_pending_process_authority.py` (authority changes). `tests/test_forecast_email_change.py` and `tests/test_forecast_email_confirmation_boundaries.py` cover the forecast effects and their transaction order.
- Playwright `web/tests/account-security.spec.ts` (mocked API).
