# Language

English and Turkish throughout: `src/pyracast/languages.py`, `src/pyracast/accounts/language.py`,
`web/src/i18n`.

- A request's language is the account preference, else the cookie, else `Accept-Language`, else Turkish for a
  Cloudflare country of TR, else English; server and web share the cases in
  `web/tests/support/language-negotiation.json`. The cookie is HttpOnly: the app reads the session answer.
- The preference changes only through the session language endpoint (app menu, public language link), the
  console's switcher and sign-up, which saves the language its form was shown in.
- Mail keeps its stored language, except mail queued without an account (a lock notice, a notice to an
  unknown or taken address), which takes the address owner's preference, if any, when sent.
- `.po` catalogs are committed, `.mo` files never; `scripts/translations.py` with `--check` fails on
  incomplete, fuzzy, unused or changed-placeholder entries. Web catalogs keep equal keys, and a test fails on
  an unread key.
