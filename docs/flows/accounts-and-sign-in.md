# Accounts and sign-in

How a person creates, enters and protects an account. Code: `src/pyracast/accounts`, screens in
`web/src/features/auth` and `web/src/features/account`. Session lock, the console gate and rate-limit
counters: [ARCHITECTURE.md](../ARCHITECTURE.md#authentication-and-sessions); session idle and absolute
limits: `src/pyracast/settings.py`.

## Rules every account change keeps

- Requests never reveal whether an address has an account: sign-up, password reset, email-change requests
  and refused sign-ins answer alike; only mail to that address, when one is sent, says what happened.
- Every pending code, sign-in step and confirmation ends when the account's credential state changes:
  password, active flag, addresses, provider identities or authenticators
  (`pyracast.accounts.processes.account_state`).
- A new credential write or sensitive action checks and writes inside
  `pyracast.accounts.processes.credential_write`, which takes the locks in the shared order
  ([ARCHITECTURE.md](../ARCHITECTURE.md#tenancy-and-authorization)).
- A password set, changed or reset, a confirmed email change, a factor added or removed, replaced recovery
  codes and a removed provider identity end the account's other sessions; connecting an identity does not.
- A sensitive change needs a confirmation by the account's strongest factor (authenticator, else password,
  else a mailed code) inside allauth's reauthentication window; signing in never counts. Removing a factor
  or replacing recovery codes needs a recent second-factor proof. The prompt in
  `web/src/features/account/step-up.tsx` replays the asking action once.

## Sign-up and sign-in

- A password sign-up creates the account, its first workspace with the person as administrator and the
  language preference in one transaction; with an invitation it creates only the account, and membership
  comes from accepting the invitation ([workspace-membership.md](workspace-membership.md)).
- A password sign-up, unless throttled, never answers before a floor set in `src/pyracast/settings.py`, so
  timing reveals nothing.
- The mailed code confirms the address only in the session that signed up. From any other session a password
  reset confirms it; signing up again only mails that the account exists.
- A refused password sign-in (unknown, ambiguous or unconfirmed address, inactive account, staff without an
  operator factor) answers like a wrong password, with the same database reads. Only an administrator's
  unconfirmed address gets a mailed code instead. A failed sign-in counts towards the address's daily lock
  only once its check has finished; the lock's one notice a day commits on its own, so a rollback cannot
  drop it.
- Staff and superusers sign in only while they hold an authenticator or passkey and manage no factor in the
  app: the operator provisions them ([platform-admin-access.md](platform-admin-access.md)).

## Passwords and email change

- A reset works by mailed code only (a system check in `src/pyracast/accounts/checks.py` keeps code mode
  on) and only in the browser session that asked; it does not sign in and ends every session of the account.
  It proves the mailbox: it verifies an unverified sign-up address and replaces a squatter's password; among
  several unverified claimants only the oldest active account can recover.
- A successful password change answers 401 on purpose: the session that made it has ended too.
- Confirming a new address replaces the old one on the account and on the forecast email lists of its
  workspaces, paused schedules and trashed plants included, in one transaction
  ([forecast-email.md](forecast-email.md)).

## Google and Microsoft

- Providers come only from client credentials in the environment; provider rows in the database have no
  effect.
- An identity is never matched to an account by email and never signs up by itself; provider tokens are
  never stored. Google vouches for an address only when it marks it verified and it is a gmail.com or
  hosted-domain address; Microsoft addresses are always verified by mailed code.
- The callback only verifies and stores the login for the browser session that started it, after releasing
  that session's lock; the app completes sign-in or connection in a separate request. The session cookie
  stays `SameSite=Lax` so the top-level callback carries it.
- A provider navigation that fails returns to the app with an error to show, never a JSON body, and leaves
  the session as stored (`pyracast.api.error_pages.failure`).
- Connecting needs a fresh confirmation before the redirect and again at completion. An identity can be
  removed only while a usable password with a verified address, or an identity of an enabled provider,
  remains.

## Terms of use

- The sign-up form shows the terms and a separate privacy link. The code email carries both links.
- The account records the version, time and action. A workspace administrator can read and accept the
  current version from the workspace bar while continuing to work. Anonymising an account preserves
  this record under its anonymised account ID.
- For a future change, publish the dated terms and notify workspace administrators by email at least
  30 days before it applies. Update the version with the published date so the in-app notice appears
  in the same release. A change to an existing customer's disadvantage requires acceptance.
