# Language

English and Turkish negotiation, preference storage and translation catalog workflow across
backend, web and mail.

## Where

- `src/pyracast/languages.py`, `src/pyracast/accounts/language.py` — backend negotiation and
  stored account preference.
- `web/src/i18n/request-language.ts`, `web/src/proxy.ts` — frontend negotiation and cookie
  handling.
- `web/tests/support/language-negotiation.json` — shared negotiation contract cases.
- `scripts/translations.py`, `.gitattributes` — `.po` catalog checks, sorting and merge driver.

## How it works

1. Request language resolves in order: account preference, HttpOnly cookie, `Accept-Language`,
   Turkish for Cloudflare country `TR`, else English (shared between server and web via
   `web/tests/support/language-negotiation.json`). The browser app reads the resolved language
   from the session response because the cookie is HttpOnly.
2. Stored preference changes only via the session language endpoint (sign-in screen, Account
   page, public language link), the console switcher, or sign-up (which saves the language
   shown on the form).
3. Mail keeps its stored language, except mail queued without an account (lock notices,
   unknown or taken addresses), which uses the address owner's preference when sent.

## Must hold

- **Catalog discipline:** commit `.po` catalogs, never `.mo` files. `scripts/translations.py`
  `--check` fails on incomplete, fuzzy, unused, unsorted or changed-placeholder entries
  (`--sort` enforces gettext order so concurrent branches touch disjoint lines). Web catalogs
  keep equal keys and tests fail on unread keys.
- **Catalog merges:** `.gitattributes` binds `*.po` to the `translations` merge driver
  (entry-by-entry merge; conflicts only when both sides edit the same entry). Git activates it
  only when configured on the command:
  `git -c merge.translations.driver="uv run --locked python scripts/translations.py --merge %O %A %B" rebase origin/main`
  (works with `merge` as well).
