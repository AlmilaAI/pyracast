# Public site

The marketing, legal and market-law pages: `web/src/features/public-site`,
`web/src/lib/public-metadata.ts`, `web/src/proxy.ts`.

- A public page renders from copy held in code with no database or API call; only its language link calls
  the API.
- The front page shows the morning email itself, rendered for an invented plant from the email's own template
  by `scripts/generate_example_mail.py`; a test fails while the stored one differs from the template.
- It offers one next step, an email to us: a plant we already follow has a workspace, and a new account would
  start a second one. It promises nothing in figures: closeness is shown on the reader's own plant.
- Guides live as Markdoc files under `content/TR/tr/<slug>.md` with dated rules in `content/rules/TR/rules.json`
  and pictures in `content/media/` (authoring reference: `content/README.md`).
  `npm --prefix web run content:build` validates them with Zod, YAML and Markdoc and writes `bundle.json`
  with its `schemaVersion`; rule references stay references so values follow the day.
- At runtime the web app reads only `bundle.json` through the `current` symlink in `PYRACAST_CONTENT_DIR`
  (defaulting to `content/`), keeping the last valid bundle in memory if the pointer is missing, broken or
  incompatible. Interactive calculators (`marketPages` in `web/src/lib/public-metadata.ts`) ship with the app.
- The list page (`/tr/rehber/`), Atom feed (`/tr/rehber/feed.xml`), dynamic sitemap and `web/src/proxy.ts`
  read the live bundle; unknown paths return `X-Robots-Tag: noindex, nofollow`.
- Static pages join `web/src/lib/public-metadata.ts`. The site origin is also written in
  `web/src/app/layout.tsx`; change both together.
- The path decides a page's language. The proxy overwrites any client-sent language header and sends a
  visitor from `/` to `/tr/` only when their cookie or `Accept-Language` chooses Turkish (never by country);
  every other public page opens in the language of its path. The language link sets the language cookie and,
  for a signed-in visitor, saves the account's preference too.
