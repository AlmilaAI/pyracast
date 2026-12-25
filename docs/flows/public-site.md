# Public site

The marketing, legal and market-law pages: `web/src/features/public-site`,
`web/src/lib/public-metadata.ts`, `web/src/proxy.ts`.

- A public page renders from copy held in code with no database or API call; only its language link calls
  the API.
- The front page shows the morning email itself, rendered for an invented plant from the email's own template
  by `scripts/generate_example_mail.py`; a test fails while the stored one differs from the template.
- It offers one next step, an email to us: a plant we already follow has a workspace, and a new account would
  start a second one. It promises nothing in figures: closeness is shown on the reader's own plant.
- A page about one market's law names its market and language in `marketPages` and has no twin: its language
  link opens the front page. Its figures come only from the dated register `web/src/lib/market-rules.ts` (read
  from the primary text) or dated market observations in `web/src/features/public-site/figures.ts`; a figure
  typed into its copy fails a test. A changed rule is a new version there.
- A new page joins the page list in `web/src/lib/public-metadata.ts`, which the sitemap and the proxy read.
  The site origin is also written in `web/src/app/layout.tsx`; change both together.
- The path decides a page's language. The proxy overwrites any client-sent language header and sends a
  visitor whose language resolves to Turkish from `/` to `/tr/`; every other public page opens in the
  language of its path. The language link sets the language cookie and, for a signed-in visitor, saves the
  account's preference too.
