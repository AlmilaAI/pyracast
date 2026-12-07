# Sign in and sign out

A customer or platform administrator signs in with a discoverable passkey or email and password.
The browser API can park a login in a pending stage (email verification, then the enrolled second
factor) that resumes after a reload. **Signing out** replaces every screen until the session is
deleted, and the document then reloads at its address. Leaving a pending sign-in stage deletes
the session and reads `/api/session/` again.

On browsers that support passkey autofill, the email field offers matching discoverable passkeys alongside saved passwords. Selecting one asks the device to verify the person and identifies the account. **Sign in with a passkey** opens the browser's picker explicitly, including another device or security key where supported. Password and provider sign-in offer the account's enrolled second factors. The platform administrator starts on the TOTP bridge and uses passkeys once the [first key is active](operator-passkeys.md).

## Entry points

- `GET|POST /api/auth/browser/v1/auth/webauthn/login` starts and finishes a discoverable sign-in. The GET accepts no account identifier. `GET|POST .../auth/webauthn/authenticate` completes a pending second factor. Both use the existing Django session, CSRF protection and server-side membership checks.
- Once the session probe offers passwordless sign-in, the login form starts conditional mediation on supported browsers. The `username webauthn` field exposes the browser's suggestions. Choosing another method or leaving the form cancels the request. After an idle challenge expires, focusing the field or returning to the tab can start a fresh one.
- The session holds one five-minute challenge for explicit ceremonies and one for conditional login. A conditional GET (`?autofill`) can supersede an older suggestion in another tab. The corresponding POST echoes the challenge in the query so an old tab cannot consume the current challenge. Verification uses the signed challenge, exact `PYRACAST_PUBLIC_ORIGIN`, RP ID and operation, and consumes the matching attempt. Signed-in sessions and pending sign-in or password-reset stages refuse conditional login.
- A valid passwordless assertion takes the account lock and rechecks that the credential still
  belongs to an active account before issuing the session. Customer workspace authorization
  uses live memberships and console authorization uses the platform role and live MFA evidence.
- A refused passkey assertion writes one `mfa_failed` line. Dismissing the device prompt sends no answer.
- Production uses HTTPS. For a local browser ceremony, use `localhost` for both the public origin and the browser URL. Registration and removal end earlier confirmations, so the next sensitive action asks for a fresh proof.

- Screen: `web/src/features/auth/auth.tsx` `Auth` (modes `login`, `mfa`, pending `verify`; parts in `features/auth/steps`), rendered by `RequireUser` while `/api/session/` has no user; calls go through `web/src/lib/auth-api.ts` `authRequest`. A code stage offers one exit that ends the pending sign-in through `DELETE auth/session`. A session with `can_admin` is then sent to the console path (`/admin/` or the validated `next`) by `features/session/entry.tsx`.
- On the second-factor screen, an offered passkey is primary when the browser supports it. An offered code is primary when it is the only usable method. The different-account action is secondary.
- Only the allauth routes of `src/pyracast/accounts/auth_urls.py` exist; stock routes outside it answer 404. `POST /api/auth/browser/v1/auth/login` -> `pyracast.accounts.headless.LoginView`; `POST .../auth/email/verify` -> `headless.VerifyEmailView`; `POST .../auth/2fa/authenticate` -> `pyracast.accounts.mfa_views.AuthenticateView`; `GET .../auth/session` -> allauth `SessionView` (pending-flow probe on mount); `DELETE .../auth/session` -> the same view, called by `signOut` in `lib/session-client.ts` (sign-out button, stage exits, and "Use another account" in `features/workspace/accept-invitation.tsx` with `keepInvitation`); `GET|DELETE .../auth/sessions` -> `accounts.devices.SessionsView`.
- `GET /api/session/` -> `pyracast.api.session.SessionView` (user, CSRF token, `can_admin`, `expires_at`, `idle_seconds`, `session_tag`); `POST /admin/logout/` -> `pyracast.platform_admin.access.logout` (outside the console gate, CSRF-protected, POST only); `/admin/login/` only redirects: to the console path when permitted, to `/app/` for a signed-in refusal, else to `/app/?next=<console path>`.

## Sequence

```mermaid
sequenceDiagram
    participant W as Auth screen
    participant API as Django middleware and allauth views
    participant DB as PostgreSQL
    W->>API: GET auth/session on mount
    API-->>W: 401 with flows, a pending flow selects the mode
    W->>API: POST auth/login with typed email, password and X-CSRFToken
    API->>DB: session advisory lock, login_failed and login_failed_ip reservations, then one transaction locking the identified account's rows
    alt wrong or unknown credentials, ambiguous email, inactive user or privileged user without TOTP or a passkey
        API-->>W: 400 email_password_mismatch
    else failed-login limit reached
        API-->>W: 400 too_many_login_attempts, login_locked logged
    else email not verified
        API->>DB: verification code intent, step stamped with the account state
        API-->>W: 401 pending verify_email
        W->>API: POST auth/email/verify with the code
        API->>DB: lock the account rows, mark address verified, then the next stage
        API-->>W: 400 key, 409 step ended, 401 pending mfa_authenticate or 200
    else an authenticator enrolled
        API-->>W: 401 pending mfa_authenticate
        W->>API: Submit a code or WebAuthn assertion for the pending stage
        API->>DB: Lock account rows and check the proof before completing sign-in
        API-->>W: 400 refused proof, 401 step ended or 200
    else no further stage
        API->>DB: new session key and tag, time markers, authority record, usersession row
        API-->>W: 200 is_authenticated
    end
    W->>API: after a 200, GET /api/session/ for the rotated CSRF token and can_admin
    W->>API: DELETE auth/session on sign out, with the session tag
    API->>DB: delete django_session and usersession rows
    API-->>W: 401 anonymous, then GET /api/session/ returns no user
```

## Data

| Table | R/W | What |
| --- | --- | --- |
| `auth_user` | R/W | Password check and flags; locked with the account's other rows (`processes.account_state`); Django updates `last_login` |
| `account_emailaddress` | R/W | Identity lookup and verified check; address marked verified by the email code |
| `mfa_authenticator`, `socialaccount_socialaccount` | R/W, R | Privileged factor check, proof validation, recovery-code use and `last_used_at`. Both tables contribute to the credential state a pending step rests on. |
| `django_session` | R/W | Pending login state with its credential-state stamp, session tag, authority record; row deleted on sign out or `SessionLifetime` expiry |
| `usersessions_usersession` | R/W | User's stale rows purged and a row created on login, deleted on sign out |
| `notifications_outboundmail` | W | Verification code intent for an unverified address; daily-lock notice `account/email/login_locked` |
| `pyracast_authentication_cache` | R/W | Rate-limit counters, finished-failure entries and used-TOTP markers via the autocommit `auth_cache` connection |

## Authorization

- Allauth browser views are public. `CsrfViewMiddleware` rejects any POST or DELETE without the
  token. `AuthenticationBackend` refuses inactive users and staff or superusers without a
  TOTP authenticator or passkey exactly like a wrong password. `pyracast.api.session` reports
  `can_admin` for an active staff superuser with live MFA evidence in the session. The console
  checks it per request. `SessionLifetime` logs out sessions older than 90 days, idle for 30
  days or lacking valid time markers, writing `session_expired` before `logout`. A request with
  another session's `X-Session-Tag` gets 409 `session_changed`. The session read remains available.

## Failure paths

| Condition | Result |
| --- | --- |
| Missing or wrong CSRF token | 403 `csrf_failed` |
| Wrong password, unknown or ambiguous email, inactive user, staff or superuser without TOTP or a passkey | 400 `email_password_mismatch` on `password`, identical in every case |
| Password over 1024 characters | 400 `max_length` on `password`, before hashing |
| `login_failed_ip` (10 failed passwords or MFA codes per 10 min per IP) or `login_failed` (5 per 10 min and 100 per day per address), or an unverified address mailed a code under a minute ago (`confirm_email`) | 400 `too_many_login_attempts`, worded by `AccountAdapter.validation_error` to cover both causes; a refused password check logs `login_locked`. A refused attempt keeps no slot; a password reset clears the address limits |
| 100 finished failures of an address in a day, and each attempt refused while it is locked on them | One `account/email/login_locked` intent per address and 24 hours (`mail_intents.enqueue_lock_notice`, written through `auth_cache` so a rolled-back sign-in keeps it) |
| `login` limit (20 per minute per IP) or session lock held for 5 s | 429, or 429 `session_busy` with `retry_after` and `Retry-After: 1`; both log `authentication_request_throttled` |
| POST login while signed in | 409 before the input is read; no failure is counted |
| Wrong or reused MFA code | 400 `incorrect_code`, counted towards `login_failed_ip`; beyond that limit or 5 attempts per user in 10 min (100 per day) 400 `too_many_login_attempts`; success clears the per-user counter only |
| Stored TOTP secret cannot be decrypted | 403 from `MFAAdapter.decrypt` |
| 2fa authenticate without a pending stage or after 15 minutes | 401 with flows; screen shows `unableSignIn` |
| Credential state of the account changed since the step started | Second factor: 401, step cleared; email code: 409 |
| Mail cannot be delivered for the verification code | 401 pending `verify_email` as on success; the worker retries or ends the intent |
| Sign-out DELETE fails or carries another session's tag | "Signing out" stays, across history, with the error and Retry (409 `session_changed`: nothing ends); Retry signs out again |
| A tagged request while this tab's sign-out is pending (other than its DELETE), or after its confirmed sign-out | Not sent: `NotSentError` (`Errors.notSentSigningOut`), not taken for a lost answer |

## Rules and invariants

- allauth checks email verification before the second factor. The pending stage times out after
  15 minutes (`ACCOUNT_LOGIN_TIMEOUT = 900`). `SessionRequestSerialization` holds a PostgreSQL
  advisory lock per session cookie for the whole request.
- `AccountAdapter.pre_authenticate` reserves the client and address failure slots before the check and refuses when either is full; `authenticate` releases them on success or error, so only finished failures count towards the daily lock. The only backend is `pyracast.accounts.authentication.AuthenticationBackend`; login identity is one verified address match, or the sole unverified primary address of a user with no other address; several verified matches never authenticate.
- A sign-in runs in one transaction opened before the credentials are validated (`processes.starting`): the failure budgets refuse without taking a lock, then the identified account's rows are locked, so concurrent sign-ins of one account serialize, and the steps it starts are stamped from those rows. A step's completion rechecks the stamp under the same locks and commits the sign-in under them, so a credential change started meanwhile commits after it or ends the step. The second-factor completion takes the locks before its code is checked, so a refused completion uses no code.
- A sign-in issues a new session tag and key; sign-out removes the session's device record. Rate-limit counters and used-TOTP markers use a separate autocommit connection so a rolled-back request cannot reset them. A signed-in session's cookie lasts for what is left of the 90 days (flow `session-and-csrf`); `last_activity_at` is refreshed at most once a minute. The screen learns of expiry from the focus or visibility refetch of `/api/session/`, from a failed request answering `not_authenticated` or `session_ended`, or from a security action's `refreshExpiredSession`.
- A sign-out begun from a signed-in document first records the end of its session in the saved copy's database, also where no copy exists (it creates the database then): one transaction writes the mark `["ended", at, session]` and pauses that session's holder, emptying `plants` and `days`; a holder another session activated meanwhile is left as it is. Once it committed, no window can create, activate, refresh or show a copy for that session, also one opened while the sign-out is in flight. The record waits for neither the copy's lock nor the document's queue. The DELETE is sent only once the record committed. When it cannot commit within 10 s (the store's code does not load, the transaction fails, or it is still waiting and is aborted), the document deletes the whole database with `indexedDB.deleteDatabase` and then sends the DELETE; a person can always sign out. That deletion leaves no mark, so another window of that session can keep figures again before the DELETE ends the session (flow `saved-figures`). When the DELETE fails, the session stays marked as ended on this device, or the database is gone. A build whose saved figures are withdrawn sends the DELETE at once.

## Tests

- `tests/test_passkeys.py` covers sign-in, step-up, removal, account roles, CSRF, expiry and origin. `tests/e2e/test_passkeys_spec.py` runs the browser flow with a Chromium virtual authenticator.

- pytest: `tests/test_session.py` (login, CSRF, logout, generic errors), `tests/test_auth_lifecycle.py` (TOTP and recovery codes, replay, oversized password, the `confirm_email` throttle), `tests/test_session_tag.py`, `tests/test_pending_process_authority.py`, `tests/test_authentication_limits.py` (failed-login limits, the daily lock and its notice, the 15 minute stage expiry, the signed-in 409).
- Playwright (mocked API): `web/tests/auth-registration.spec.ts`, `web/tests/session-tag.spec.ts`, `web/tests/session-sign-out.spec.ts` (the sign-out state, its failures and Retry, requests not sent meanwhile), `web/tests/saved-copy.spec.ts` (removal of the saved figures at sign-out). Real browser: `web/integration/auth-security.spec.ts`, `web/integration/admin-csp.spec.ts` (admin sign-out).
