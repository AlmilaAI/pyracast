# Accounts and sign-in

Creating, entering, confirming and changing accounts, credentials and terms acceptance.
Shared session lock, console gate and rate limits live in
[ARCHITECTURE.md](../ARCHITECTURE.md#authentication-and-sessions); session limits live in
`src/pyracast/settings.py`.

## Where

- `src/pyracast/accounts/` — `processes.py` (`credential_write`, `account_state`),
  `signup.py`, `social.py`, `social_views.py`, `terms.py` (`TERMS_VERSION`), `feed_tokens.py`,
  `checks.py`.
- `src/pyracast/api/feed_tokens.py`, `error_pages.py` — feed-token step-up and OAuth error
  redirect (`failure`).
- `web/src/features/auth/auth.tsx`, `web/src/features/account/step-up.tsx` — auth screens and
  strongest-factor step-up prompt.

## How it works

1. Password sign-up creates the account, first workspace (as admin) and language in one
   transaction; with an invitation it creates only the account
   ([workspace-membership.md](workspace-membership.md)).
2. The verification code confirms the address only in the requesting session; elsewhere,
   password reset confirms it and replaces any unverified squatter's password (oldest active
   account wins).
3. Password reset uses mailed codes only (`accounts/checks.py`), works only in the requesting
   session, does not sign in, and ends all sessions.
4. OAuth (`social.py`, `social_views.py`) reads only environment credentials (DB rows ignored),
   releases the session lock before storing the login, and finishes in a separate request
   (`SameSite=Lax`).
5. `auth.tsx` holds `LaunchCard` once on mount (`holdLaunch`, capped) while early sign-in
   options settle to prevent layout shift, never blocking sign-in or re-entering once a form
   appears.

## Must hold

- **No enumeration & lock notice:** sign-up, reset, email change and refused sign-ins
  (unknown, ambiguous, unconfirmed, inactive, or staff without factor) answer alike with
  matching DB reads; sign-up keeps a timing floor in `settings.py`. Only an admin's unconfirmed
  address gets a mailed code on sign-in. The daily lock counts only finished failed attempts;
  its one-per-24h notice commits on its own connection so rollbacks cannot drop it.
- **State invalidation:** changing password, active flag, addresses, provider identities or
  authenticators (`pyracast.accounts.processes.account_state`) ends every pending code, step
  and confirmation.
- **Step-up and locks:** credential writes, sensitive actions and `PortfolioFeedToken`
  mint/rotate/revoke (`api/feed_tokens.py`) run in `pyracast.accounts.processes.credential_write`
  requiring strongest-factor confirmation (authenticator, else password, else mailed code;
  signing in never counts). Removing a factor or replacing recovery codes requires recent
  second-factor proof.
- **Session termination:** password set/change/reset, confirmed email change, factor changes,
  replaced recovery codes and removed identities end other sessions (password change ends the
  caller's too, returning 401); connecting an identity does not.
- **Email change:** confirming updates the account and all workspace forecast email lists
  (including paused and trashed plants) atomically ([forecast-email.md](forecast-email.md)).
- **Social safety:** never match by email, auto-sign-up or store tokens. Connecting requires
  fresh confirmation before redirect and at completion, by the same user who started it.
  Google vouches only for verified gmail.com/hosted-domain addresses; Microsoft always needs a
  mailed code. Failed navigations render an error page, never JSON. Removing an identity
  requires a remaining usable password with verified email or another enabled provider.
- **Staff and terms:** staff/superusers sign in only with an operator-provisioned factor
  ([platform-admin-access.md](platform-admin-access.md)). App terms use `TERMS_VERSION` in
  `src/pyracast/accounts/terms.py` (distinct from offer terms in
  `src/pyracast/outreach/offer_terms.py`); records survive erasure under the anonymised ID,
  and paid periods keep their offer terms unless newer app terms are accepted.
