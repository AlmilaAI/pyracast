# Platform console access: MFA gate, SPA hand-off, confirmation, shared shell and logout

The [support visit](support-visit.md) entry checks the same recent proof on the workspace page.
A passkey prompt confirms the operator's submission. During the code bridge the form submits the
reason and code together. A visit record lists localized subjects under **Data viewed** and localized
actions and editing switches under **Changes**. Each entry includes its time and, when recorded, the
plant. Both lists run oldest first. Unknown historical operations show the recorded resource in a
localized sentence. The record shows **No changes** until a change is made.

A platform administrator reaches `/admin/` through the SPA hand-off (`can_admin` in the session
projection) or a console URL. Django admits active staff superusers whose sessions have evidence
from a live authenticator. A [passkey](operator-passkeys.md) supplies that proof once activated.
Until then, the bootstrap authenticator app and existing recovery codes still work. Console
reads need a sign-in or confirmation within one hour. Console changes need confirmation within
300 seconds.

## Entry points

- `GET|POST /admin/login/` - `pyracast.platform_admin.site.PlatformAdminSite.login` (`never_cache`, outside the gate). Actor: anyone. The return address `next` is kept only when `navigation.console_path` accepts it (same origin, under `/admin/`, no unsafe segments), else `/admin/`. A permitted administrator goes to it; an anonymous visitor to `/app/?next=<it>`; a signed-in account without console access to `/app/`, with an `authorization_denied` line (`platform_admin_required`, view `admin/login/`).
- Every other console route (workspace pages, record browser, `jsi18n/`) is built by `PlatformAdminSite.admin_view`: Django's gate (`has_permission` = `authorization.has_platform_admin_session`), then `confirmed` (the proof window of the method), then `failures.contained`.
- `GET /admin/` - `PlatformAdminSite.landing`: follows once a console path a provider sign-in stored in the session (`CONSOLE_RETURN`, checked again with `console_path`), else renders the overview.
- `GET|POST /admin/confirm/` - `pyracast.platform_admin.access.confirm`: asks for a passkey or a bridge code and returns to the validated console path in `next`.
- `GET /admin/passkeys/` opens the platform account's [passkey management](operator-passkeys.md).
- `POST /admin/logout/` - `access.logout` (`auth.logout`, then `/app/`); outside the gate.
- `POST /admin/language/` - `access.language` (shell switcher; stores the account preference, returns to `next`).
- `GET /admin/password_change/` - `RedirectView` to `/app/account/`.
- SPA: `web/src/features/session/entry.tsx` `Entry` (at `/app/`, for `can_admin` it does `window.location.replace` to the checked `next` or `/admin/`) and the `Administration` link in `web/src/features/workspace/workspace-shell.tsx`.
- Shell: `src/pyracast/regions/templates/admin/workspace/base.html`, `admin-workspace.css`, `admin-workspace.js`. The rail draws the brand kit's mark (decorative, fills from `.brand-mark-sun` and `.brand-mark-bar`) beside "Pyracast console", which also names the site header, site title, index title, page titles, eyebrow and the rail navigation. "Account security" opens `/app/account/`, which offers "Pyracast console" to return and uses the [platform account navigation rules](workspace-switching.md); "Passkeys" opens `/admin/passkeys/`. `admin-workspace.css` declares every console colour once in its one `:root` (the brand families under the web names and values, the `--teal-*` accent and `--success`, `--success-soft`, `--success-line` for positive badges, completed steps and default notices); rules and console templates write no colour literal.
- Ordinary console pages and stock records offer **Add a passkey** while the administrator is on
  the code bridge. The passkey section and confirmation screen have their own actions.
- Supported passkey browsers confirm stale console work submissions inline. The draft stays open
  while `admin-passkeys.js` gets proof from the same-origin WebAuthn endpoint using the form's CSRF
  token. Successful proof resumes the selected action once through native form submission, including
  validation and any form-specific submit handler. A dismissed prompt or an unclear answer leaves
  the draft available for another press.
- Operator: `pyracast bootstrap_admin` creates the administrator and its TOTP bridge (`platform-admin-bootstrap`).

## Sequence

```mermaid
sequenceDiagram
    actor U as Admin
    participant S as SPA app
    participant D as Django
    participant DB as PostgreSQL
    U->>D: "GET /admin/plants/"
    D->>DB: "session advisory lock, django_session, auth_user, mfa_authenticator"
    alt active staff superuser, MFA record names a live authenticator
        D-->>U: "200 console page on base.html"
    else anonymous, customer, staff only or no MFA evidence
        D-->>U: "302 /admin/login/?next=/admin/plants/"
        U->>D: "GET /admin/login/?next=/admin/plants/"
        D-->>U: "302 /app/?next=/admin/plants/"
        U->>S: "open /app/, sign in with a passkey or password and second factor"
        S->>D: "complete sign-in and any second-factor stage"
        D->>DB: "store mfa authentication record in django_session"
        S->>D: "GET /api/session/"
        D-->>S: "can_admin true"
        opt no social_callback or stored invitation token
            S-->>U: "location.replace /admin/plants/"
        end
    end
    U->>D: "POST /admin/settings/ without a recent confirmation"
    D-->>U: "403 confirmation page, nothing stored"
    U->>D: "confirm by WebAuthn assertion or bridge code"
    D->>DB: "lock account rows, check proof, record reauthentication, rotate session key"
    D-->>U: "302 back to the console page"
    U->>D: "POST /admin/logout/ with CSRF token"
    D->>DB: "logout() deletes the django_session and device rows"
    D-->>U: "302 /app/"
```

## Data

| Table | R/W | What |
| --- | --- | --- |
| `django_session` | R/W | Session and allauth `account_authentication_methods` records (MFA evidence and its `reauthenticated` marks); a confirmation rotates the key; `logout()` deletes the row. |
| `usersessions_usersession` | R/W | Device record (ip, user agent, `last_seen_at`), rotated by a confirmation; logout deletes the session's row. |
| `auth_user`, `account_emailaddress`, `socialaccount_socialaccount` | R | Role flags are read live per request. A confirmation and the language switch lock the account (`lock_account`). |
| `mfa_authenticator` | R/W | Evidence counts only while its authenticator id still exists for the same user; a spent recovery code is marked used. |
| `accounts_userlanguagepreference` | R/W | `POST /admin/language/` upserts it. |

## Authorization

- Console gate: `has_platform_admin_session` runs on every `admin_view` request, `confirm/` included. Role flags and the authenticator row are read live, so demotion or factor removal applies on the next click.
- MFA evidence (`security.has_mfa_evidence`) requires an active user and an `mfa` record in that
  user's session naming a live authenticator by both type and ID.
- GET, HEAD and OPTIONS use `CONSOLE_PROOF` (one hour). The 403 confirmation page returns to
  the requested path. **Cancel** leads there while the hourly proof holds, otherwise to `/app/`.
- Unsafe requests, including the language switch, use `CONFIRMATION` (300 seconds from
  reauthentication). A refused write leads with **Nothing was saved** and returns to the console
  page from its Referer. A credential change ends earlier confirmations. Sign-out and
  confirmation itself are exempt. [Support entry](support-visit.md) and the
  [passkey](operator-passkeys.md) add, verify and removal routes apply their own proof checks.
  Support entry checks whether the passkey confirmation is still current under the account lock.
  Activation and removal check the locked account's platform role before comparing the session's
  authority record. An operator who has lost the role receives the console's permission-denied 403.
- Other console writes of business data take no account locks: one that passed its check before a credential change committed completes, and the next request is refused.
- Password and provider sign-in refuse staff or superusers without a provisioned TOTP factor or
  passkey. Customer accounts never satisfy the role gate.
- SPA: `SessionUserOutput.get_can_admin` uses the same predicate and only steers navigation; domain operations the console calls re-check `require_platform_admin` (active staff superuser, no MFA). `/admin/login/` and `get_can_admin` must keep equal rules, or `/admin/` and `/app/` would redirect to each other.
- CSRF: `CsrfViewMiddleware` rejects a POST without token with 403 before the gate runs, `/admin/login/` and `/admin/logout/` included.

## Failure paths

If the server confirms a passkey answer but the reply is lost, the administrator may need to sign in again even though the server has already recorded the confirmation or added the key.

The browser reads the validated return page by GET. In the fresh session, a protected write
requires a new confirmation and a deliberate submission.

| Condition | Result |
| --- | --- |
| Anonymous, customer, staff without superuser, superuser without MFA evidence, inactive | 302 `/admin/login/?next=<path>`, then 302 `/app/?next=<path>` (anonymous) or `/app/` (signed in without access); POST bodies discarded |
| Read on a gated route without proof in the last hour | 403 confirmation page with the requested console path as its destination |
| Unsafe method on any gated route without recent confirmation | 403 confirmation page (HTML), nothing stored. A scripted upload opens the server-provided confirmation URL by GET. Confirmation returns to the saved page and does not repeat the write |
| `confirm/` with a wrong bridge code or without the requested passkey proof | 400, the form again. A successful confirmation answers 302 to `next`. Other methods answer 405 |
| Logout or language via GET | 405 (logout for any identity; language after the gate) |
| Language outside `en`, `tr` | 400 |
| Idle over 30 days, age over 90 days or session markers missing | `SessionLifetime` records `session_expired` and calls `logout()`; the request is anonymous (first row) |
| Same session holds the advisory lock over 5 s | 503 HTML page with `Retry-After: 1`; a write is never replayed |
| Retryable database conflict or timeout on an unsafe request | Redirect to the referring console page with a retry notice (503 JSON when `Accept: application/json`); other database errors stay 500 |
| Admin signs in with a stored invitation token or a provider return | Invitation screen or account page, no hand-off |

## Rules and invariants

- The console has no login form. `?next=` is validated twice (`console_path` server side, `consoleDestination` in `entry.tsx`).
- The session lasts 30 days idle and 90 days in all (`session-and-csrf`); the console accepts its authenticator proof for one hour.
- `SessionRequestSerialization` takes a PostgreSQL advisory lock per well-formed session cookie, so requests of one session run one at a time.
- The stock model routes stay behind the same gate on Django templates (`admin-record-browser`).

## Tests

- `tests/test_console_stylesheet.py` (colours only from the `:root` tokens, no second `:root`, no repeated or relocated property, no colour in a template, every read property declared, the kit's colours), `tests/test_console_navigation.py` (also the rail mark against `web/tests/support/brand-artwork.json`), `tests/test_provider_console_return.py`, `tests/test_console_step_up.py` (stale evidence refused for every route and unsafe method, confirmation, language needs confirmation and sign-out does not, the one-hour proof of console pages), `tests/test_console_failures.py`, `tests/test_admin_workspace.py`.
- Playwright: `web/tests/auth-registration.spec.ts`, `web/integration/admin-csp.spec.ts` (live credentials).
- Gaps: browser coverage of the `social_callback` and invitation exemptions of `Entry`, and of console behaviour after session expiry.
