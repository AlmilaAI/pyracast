# Manage the platform administrator's passkeys

The platform administrator manages passkeys in the console. An account bootstrapped with an
authenticator code can still sign in and confirm changes while it sets up its first passkey.
After activation, the passkey provides the proof for sign-in, console changes and support entry.

## Entry points

- `GET /admin/passkeys/` lists the account's keys with their names, added dates and last use. The
  page has one **Add a passkey** action, including when the account has no keys.
- `GET /admin/passkeys/new/` asks for confirmation within 300 seconds before issuing
  registration options. A blank name uses **Passkey** followed by the account's key count plus one.
- `POST /admin/passkeys/new/` verifies registration and returns assertion options for the staged key.
  `POST /admin/passkeys/new/verify/` verifies its use and redirects to the list with **Passkey added**.
- `GET|POST /admin/passkeys/<id>/removal/` removes an owned key while another key remains. It
  checks the hourly console proof itself instead of the console's generic confirmation guard.
  Without a recent confirmation by another key, the page shows **Confirm with a passkey you're
  keeping.** and **Remove passkey** opens the passkey prompt first, then submits; a refusal shows
  the page again with that text as an alert.
- **Manage passkeys** on the platform Account screen links to the console. Password, address, linked
  accounts and device settings stay in the app.

## Sequence

1. The console issues a discoverable registration with required device user verification. The
   app's public origin fixes the exact origin, including its port, and the host fixes the RP ID.
   The device creates the key before the server checks the challenge, origin, RP ID and user
   verification and stages the public credential in the session.
2. The operator chooses **Use passkey** and verifies with that same credential. Assertion options
   allow only the staged credential and require user verification. Each challenge is tied to its
   route and expires after 300 seconds. An answer consumes the challenge even when the
   original confirmation has expired. Dismissing the prompt keeps the verification available
   while its challenge is live. Only verified activation adds the key to the console list.
   A device can retain a key from an abandoned attempt.
3. Under the account locks, activation stores the passkey. For the first key, it deletes the
   TOTP row and any bridge recovery-code row. Activation ends the other sessions and previous
   confirmations and queues one passkey-added notice. The verified use records a real MFA
   confirmation in the enrolling session and rotates its session key. Activation commits these
   effects with the rotated session after removing the challenge.
4. Removal rechecks ownership, the remaining key count and the newest passkey confirmation under
   the same locks. The confirmation must name a live key that will stay. Removal ends other
   sessions and confirmations and queues one passkey-removed notice. The current session retains
   its hourly console proof from the kept key.

## Authority and failure paths

- Django's console gate admits active staff superusers with live MFA evidence. Customers manage
  their own keys in Account. Staff-only accounts and customers cannot reach the operator routes.
- Activation and removal check the live session and require an active staff superuser on the
  locked account row before comparing the session's authority record. Losing that role returns
  the console's permission-denied 403. A still-authorized operator with a stale authority record
  is asked to confirm again.
- Sign-in proof opens the console for one hour. Unsafe console operations require a distinct
  confirmation inside 300 seconds. `security.has_passkey_evidence(request, within=...)` matches
  an active user's `mfa` record to its live `webauthn` row and applies the caller's proof window.
  For changes, pass `CONFIRMATION`, which only counts reauthentication.
- An expired, spent or replaced challenge returns 409. Invalid registration or assertion returns
  400, as do malformed JSON and a registration sent where a new key's use is expected.
  Dismissing the device prompt sends no answer. A device that already holds a key for the account
  is named as the reason. A browser without passkeys is told so when the page opens. A refusal
  before activation leaves the bridge usable. Removing the only key is refused. An ID outside the
  account returns 404.
- After a lost response, a 409 answer or unreadable options or staging JSON, `admin-passkeys.js`
  reads the return page by GET. It opens Add after staging, the key list after activation and the
  validated destination for a confirmation. Losing the confirmation options returns before opening
  the device prompt. A 400 or 403 during activation shows the refusal. A subsequent press of
  **Use passkey** reads the key list by GET without resending the answer. If the browser missed
  the rotated session cookie, the return page leads to sign-in. After signing in, the operator can
  see whether the key was added. Only an acknowledged confirmation submits its initiating form.
  A later protected write in the fresh session requires its own confirmation.
- A definitive verification refusal may identify a canonical credential ID absent from the
  authenticated operator's account, even when the stage or the proof expired. When that ID and
  account match the current creation attempt, a supported browser can signal the absent key to the
  authenticator using the original RP ID. The authenticator decides how to handle the signal.
- Activation and removal are atomic with session revocation and notice intent. Audit records for
  factor changes leave on commit. Refused assertions reaching the ceremony write one `mfa_failed`
  at sign-in, the second-factor step or verification of a new key. The allauth failure signal
  carries the stored authenticator when the attempted key is identifiable within the known
  account. Other failures are recorded directly as WebAuthn failures. A refused confirmation
  writes one `reauthentication_failed` with `method=mfa`.

## Recovery

Add a second key on another device and confirm that it can sign in and authorize a console change
with the first device offline. If one is lost, use the kept key to confirm removal of the lost
key, then add a replacement. If all keys are lost, use the host's
[`reset_mfa` and `bootstrap_admin`](platform-admin-bootstrap.md) commands, sign in through the
authenticator code bridge and add a passkey. The same host procedure restores code sign-in before
rolling back to a release that refuses platform passkeys.

## Tests

- `tests/test_operator_passkeys.py` covers verification, origin and RP, one-use challenges,
  role boundaries, the bridge switch, notices, rollback, concurrent removal and support entry.
- `tests/e2e/test_operator_passkeys_spec.py` and `web/integration/operator-passkeys.spec.ts` exercise
  the console with a Chromium virtual authenticator and the production content security policy.
- `web/tests/admin-passkeys.spec.ts` covers GET recovery after a lost reply, a 409, or a second
  press after activation was refused. It also covers return after fresh sign-in, submission after
  an acknowledged confirmation or with a current confirmation, dismissal, unsupported browsers
  and already registered devices, alongside the credential signal at enrollment.
- `web/tests/account-security.spec.ts` checks the Account link in English and Turkish.
