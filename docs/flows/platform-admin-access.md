# Platform administrator access

Provisioning the first administrator, console passkeys, lost factors and account erasure.
Host commands live in [DEPLOYMENT.md](../DEPLOYMENT.md).

## Where

- `src/pyracast/accounts/operator_passkeys.py` — console passkey enrolment and removal.
- `src/pyracast/accounts/management/commands/` — bootstrap and factor-reset commands.
- `src/pyracast/erasure.py` — account anonymisation, address cleanup and workspace-note scrubbing.
- `src/pyracast/accounts/models.py` — `Membership` and cascading `PortfolioFeedToken`.

## How it works

1. Bootstrap creates a platform administrator or re-enrols one without a second factor; it
   leaves a new address unverified so the first sign-in uses a mailed code (verify outbound
   mail first).
2. Enrolling the first console passkey deletes the bootstrap authenticator app and its recovery
   codes.
3. Factor reset removes every second factor (including passkeys), ends all sessions and mails a
   notice.
4. Erasure anonymises the account in place, removes credentials, sessions, addresses,
   memberships (cascading `PortfolioFeedToken` rows) and mail, and scrubs unheld matching
   addresses from workspace notes.

## Must hold

- **Bootstrap guards:** bootstrap refuses any customer account, any account that already has a
  second factor, or an address shared by two accounts.
- **Passkey guards:** adding or removing a passkey requires its own recent confirmation
  (signing in never counts). The last passkey cannot be removed, and removal is confirmed with
  a passkey that remains. Passkeys bind to the public origin's host; changing the domain makes
  all passkeys unusable (recover via factor reset, bootstrap, then enrol a passkey).
- **Erasure guards:** erasure is irreversible (backups retain prior data until expiry) and
  refuses a workspace administrator or the last platform administrator. Audit and historical
  records keep pointing at the anonymised account ID.
- **Address and note cleanup:** erasure removes from every forecast email list each address
  verified only by this person (including shared team addresses) and each entry tied only to
  their memberships. It also clears matching unheld account addresses from
  `WorkspaceTrialRoles` and `WorkspaceCallRecord`, locking `WorkspaceTrialRoles` before
  `WorkspaceCallRecord` to match `Tenant` cascade delete order.
  Matching [comparison requests](platform-console.md) lose personal fields, links and
  snapshots in the same transaction, except for addresses verified by another account.
