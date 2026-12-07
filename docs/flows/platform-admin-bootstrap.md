# Create a platform administrator and reset its authenticator by CLI

A host operator runs `pyracast bootstrap_admin --email <address>` to create a platform administrator
or enrol an existing privileged account whose factors were removed. The command asks for a new
password, shows a private QR code, setup key and link, and checks one code from the authenticator
app. It stores the account, any missing email row and the encrypted TOTP bridge in one transaction.
The administrator signs in and [adds a passkey](operator-passkeys.md) in the console.
`pyracast reset_mfa --email <address> --reason lost_device|compromised` removes every second
factor, ends all sessions and queues the reset notice.

## Entry points

- `pyracast bootstrap_admin --email [--dry-run]`: `pyracast.accounts.management.commands.bootstrap_admin` `Command.handle`, reached through the `pyracast` script in `pyproject.toml` (`pyracast.cli` `main`). Actor: operator at a terminal, locally or through `docker compose exec api` in production.
- `pyracast reset_mfa --email --reason [--dry-run]`: `pyracast.accounts.management.commands.reset_mfa` `Command.handle`.
- Shared base `pyracast.accounts.management.operator` (`OperatorCommand`): answers are read from stdin (`getpass` for passwords at a terminal), `operator_address` normalizes the address, `account_using` finds the one account that holds it.
- Documented callers: `README.md` "First administrator and demo" and `docs/DEPLOYMENT.md` step 4.
  First sign-in uses the shared app sign-in screen. The console then offers **Add a passkey**.

## Sequence

```mermaid
sequenceDiagram
    actor O as Operator
    participant C as bootstrap_admin
    participant D as PostgreSQL
    participant L as Security log
    participant P as Authenticator app
    O->>C: "--email, optional --dry-run"
    C->>D: "read the account that holds the address"
    alt invalid, shared, inactive, customer, already enrolled or address cannot sign in
        C-->>O: "CommandError, nothing written"
    else dry run
        C-->>O: "plan only, nothing asked"
    else
        O->>C: "new password twice"
        C-->>O: "QR code, setup key, setup link"
        O->>P: "scan"
        O->>C: "current code"
        C->>D: "BEGIN, advisory lock, account locks, re-read and compare"
        alt account, address or factors changed meanwhile
            C-->>O: "CommandError, rollback"
        else
            C->>D: "upsert auth_user, add missing email row, insert totp"
            C->>D: "COMMIT"
            C->>L: "admin_mfa_provisioned reason created or enrolled"
            C-->>O: "ready, username"
        end
    end
    Note over O,P: "First sign-in: password, emailed code while the address is unverified, then TOTP"
```

## Data

| Table | R/W | What |
|---|---|---|
| `auth_user` | R/W | The account holding the address (`email` or an `account_emailaddress` row, case-insensitive) is locked; a new account gets a generated username. Success sets `is_staff` and `is_superuser`, the new password and, when empty, `email`. |
| `account_emailaddress` | R/W | Reads the account's rows; inserts the address unverified when the account has none for it, primary only when it has no primary row. Never updates or deletes. |
| `mfa_authenticator` | R/W | Bootstrap inserts one `totp` row (`data.secret` = `mfa:v1:` + Fernet token, HKDF context `pyracast-mfa-credentials-v1`, keys from `SECRET_KEY` then `SECRET_KEY_FALLBACKS`). Reset deletes every factor of the account, including passkeys. |
| `django_session`, `usersessions_usersession` | W (reset) | Reset deletes the account's sessions and their device records. |
| `notifications_outboundmail` | W (reset) | One `account/email/second_factor_reset` notice to the primary address, mailed later by the notification worker. |

## Authorization

- No application authorization: the trust boundary is shell access to the host or container. There is no operator identity, password or step-up.
- Bootstrap targets no account or an active account that is `is_staff` or `is_superuser` and has no authenticator of any type; it then sets both flags. The sign-in refusals use the same test (`authorization.requires_admin_mfa`). Console admission needs active staff and superuser plus MFA evidence (`has_platform_admin_session`).
- Either platform flag bars workspace membership. PostgreSQL enforces the rule when membership or platform flags change. See [tenant authorization](tenant-authorization.md).
- `AuthenticationBackend` and `SocialAccountAdapter.pre_social_login` refuse privileged
  accounts without TOTP or a passkey. `ManageTOTPView.handle` refuses both TOTP enrolment and
  removal for them, and `ManageRecoveryCodesView.handle` refuses recovery-code management.
- Concurrency: the final step takes the advisory lock `OPERATOR_LOCK`, then the account's locks in the account lock order (addresses, provider identities, account row, authenticators), re-reads the holder and compares it with the account the run started from. Both commands share this.

## Failure paths

| Condition | Result |
|---|---|
| `--email` missing (either command) or `--reason` missing or not one of the two (reset) | argparse error, exit 2 |
| `bootstrap_admin`: the stripped, lower-cased address it stores is not plain (`operator.acquired_address`, `accounts.addresses.plain_address`, which also bounds it to 254 characters); `reset_mfa`: the address fails `validate_email` or is over 254 characters (`operator.lookup_address`, a look-up that never refuses on plain form) | `CommandError` "Enter a valid email address.", before anything is asked |
| Address held by more than one account | `CommandError` "...more than one account. Resolve that first." |
| Inactive account | `CommandError` "...is inactive. Nothing was changed." |
| Account neither staff nor superuser | `CommandError` naming a customer account; use an address of its own |
| Account already has any authenticator | `CommandError` "Reset it with reset_mfa first." |
| Existing account could not sign in afterwards with the address (not verified and not its only, primary address) | One fixed `CommandError` before anything is asked, and again under the locks; nothing stored |
| Passwords differ, password over 1,024 characters or with a null character, or refused by `AUTH_PASSWORD_VALIDATORS` | `CommandError` before the QR code is shown; nothing stored |
| Code from the app does not match | `CommandError`; nothing stored, a rerun starts clean |
| Account, address or factors changed during the run | `CommandError` "...changed while the command ran"; rolled back |
| Console cannot encode the QR (`UnicodeEncodeError`) | A fallback line; the setup key and link are still printed |
| `reset_mfa`: unknown address, account without a factor | `CommandError`; nothing changed |
| `reset_mfa`: confirmation address not retyped identically, or the address moved to another account meanwhile | `CommandError`; nothing changed |
| Privileged account without TOTP or a passkey signs in | 400 generic login error with a `login_refused` line (`mfa_not_provisioned`), or `PermissionDenied` for a provider sign-in |

## Rules and invariants

- The password, account, address row and TOTP row commit or roll back together.
  `admin_mfa_provisioned` (`reason` `created` or `enrolled`) and `mfa_reset_by_operator`
  (`reason`, `count` of rows removed) are written after the commit. Lines carry no address,
  password, code or secret and no operator identity. They go to the `pyracast.security` logger.
  The setup key and link appear only on the operator's terminal. An alert policy watches
  `admin_mfa_provisioned`.
- The secret is generated before the transaction and stored only after the operator proved the app by a valid code, so a lost terminal leaves nothing half-enrolled.
- A new address is stored unverified on purpose: while `ACCOUNT_EMAIL_VERIFICATION = "mandatory"` holds, the first sign-in runs the emailed code before TOTP, proving mailbox ownership. A verified address skips that step. Sign-in accepts an unverified address only for the account whose only address row it is, primary; hence the refusal before anything is stored.
- Bootstrap calls `TOTP.activate` directly, creates no recovery-code row and writes the
  provisioning event. Both commands change the account's credential state, which ends its
  pending sign-in steps and reauthentications.
- `reset_mfa` removes factors of any account, ends its sessions (`sessions_revoked`, reason `mfa_reset`) and queues the notice in the same transaction; a failure after the notice is stored rolls everything back. The next step it prints is `bootstrap_admin` for a privileged account, Account settings for a customer.
- Bootstrap never replaces a factor and never changes an existing address.

## Tests

- `tests/test_admin_mfa_bootstrap.py`: terminal output, TOTP-only setup, the passkey instruction,
  re-enrolment, dry run, input refusals, concurrent changes, pending steps, and sign-in.
- `tests/test_plain_addresses.py` (bootstrap refuses an address that is not plain and stores the lower-cased one; a factor reset still finds an account whose address is not plain), `tests/test_address_boundaries.py` (the look-up's 254-character bound).
- `tests/test_mfa_reset.py`: factors, sessions and notice removed together, dispatcher publishes the notice in the account language, rollback after a stored notice, re-enrolment after a reset, ended pending steps, dry run, refusals and confirmation mismatches.
- `tests/test_session_serialization.py` `test_a_bootstrapped_administrator_needs_the_authenticator_after_the_email_code`: bootstrap, emailed code, TOTP, then `/admin/` 200.
- `tests/test_mfa_secrets.py` (adapter encryption, `test_administrators_cannot_remove_their_required_factor`), `tests/test_admin_recovery_security.py` (customer-only factor removal).
- Gaps: the alert policy; no browser test covers command output to sign-in (`tests/support/browser.py` seeds the administrator through the ORM).
