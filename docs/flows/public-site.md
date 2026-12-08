# Public site

The marketing and legal pages: `web/src/features/public-site`, `web/src/lib/public-metadata.ts`,
`web/src/proxy.ts`.

- A public page renders from copy held in code with no database or API call; only its language link calls
  the API.
- A new page joins the page list in `web/src/lib/public-metadata.ts`, which the sitemap and the proxy read.
  The site origin is also written in `web/src/app/layout.tsx`; change both together.
- The path decides a page's language. The proxy overwrites any client-sent language header and sends a
  visitor whose language resolves to Turkish from an English path to the Turkish one. The language link sets
  the language cookie and, for a signed-in visitor, saves the account's preference too.
