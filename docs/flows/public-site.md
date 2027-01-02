# Public site

Marketing, legal, calculator and market-law pages served without database or API reads (except
the language link).

## Where

- `web/src/features/public-site/site-frame.tsx` — skip link, motion and phone menu of every
  page; `site-shell.tsx` — header and footer of all pages but the home page.
- `web/src/features/public-site/home-page.tsx`, `home/` — home page with its own header and
  footer; `home/field/solar-field.tsx` is the picture over the clock.
- `web/src/features/public-site/use-plant-search.ts` — search of both plant finders
  (`home/plant-entry.tsx`, `plant-finder.tsx` at the foot of guides and calculators).
- `web/src/proxy.ts` — canonical redirects, trailing slashes, language negotiation, CSP and
  withdrawn/missing content responses.
- `web/src/lib/public-metadata.ts`, `web/src/app/sitemap.ts` — static public route metadata
  and dynamic sitemap.
- Standalone app-shipped routes (outside `public-metadata.ts`, registered in `web/src/proxy.ts`
  and `web/src/app/sitemap.ts`): `/tr/hesapla/kirpma/` (`clipping-lab-metadata.ts`),
  `/tr/hesapla/tahmin-dosyasi/` (`forecast-file-metadata.ts`), `/eu-15min/`
  (`eu15-metadata.ts`), `/how-we-measure-forecasts/` (`methodology-metadata.ts`),
  `/solar-timestamp-alignment/` (`timestamp-alignment-metadata.ts`) under
  `web/src/lib/`.

## How it works

1. `web/src/proxy.ts` issues 308 redirects for `/en/` -> `/`, `legacyKupstPath` -> `kupstPath`,
   `legacyTurkishContactPath` (`/tr/contact/`) -> `/tr/iletisim/`, and missing trailing slashes,
   then resolves static pages (including `/tr/hesapla/` in `marketPages`), the standalone app
   routes, and content-backed routes (`/tr/rehber/*` and `/tr/hesapla/kupst/`). It exempts only
   the exact static path `/.well-known/security.txt`.
2. Content-backed guides (`content/TR/tr/<slug>.md`, `content/rules/TR/rules.json`,
   `content/media/`, compiled by `npm --prefix web run content:build`) load `bundle.json`
   through the `current` symlink in `PYRACAST_CONTENT_DIR` and combine at runtime with
   [console rates](publishing.md#market-rates). Unknown paths send `X-Robots-Tag: noindex, nofollow`.
3. Plant finders load `web/src/features/public-site/licensed-plants.json`
   (public name, EIC, province) on focus. Sign-up passes EIC and name through
   `web/src/lib/chosen-plant.ts` and `?plant=<eic>` to `web/src/features/auth/auth.tsx`; without
   a script the home page sends a typed EIC in a form.
4. On the home page `home/claims.ts` writes the sentences that hold figures from
   `kgup-accuracy.json` and leaves out any the file no longer supports; without the file the
   page has no comparison. `home/shortfall-cost.ts` settles the dearest sampled day by that
   day's [settlement rules](../MARKET.md#what-an-error-costs); without them the section is absent.
   `home/example-day.ts` holds tomorrow's example (sun, tracker, MWh) for clock, field, table,
   copied hours and Excel; `home/example.tsx` renders the server's hour first and moves on at
   midnight in Türkiye.
5. `.github/workflows/market-rules-watch.yml` runs `scripts/watch_market_rules.py`, the rule
   watcher, twice daily to scan Resmî Gazete indexes and Mükerrer editions, opening `market-rules` issues for
   matches and warning ahead of expiring `validUntil` rows or `balancing.quarterHour`.

## Must hold

- **NotFound preload hazard:** `web/src/app/not-found.tsx` MUST pass `includeMotion={false}` to
  `SiteShell`: Next.js serializes `NotFound`
  into every route's RSC payload and would otherwise emit an unused `/solar/motion.css` preload
  on `/app/`.
- **Language:** path decides page language; `web/src/proxy.ts` overwrites
  any client language header and redirects `/` to `/tr/` only on cookie or `Accept-Language`
  (never by country or IP location).
- **Accuracy figures stay on the server:** browser parts of the home page get finished texts;
  none imports `home-copy.ts` or `kgup-accuracy.json`.
- **One seam for the field:** clock, hours, table, copy and Excel work without `home/field/`;
  it gets plant counts and a minute and reports drags and its sky.
- **Source credits:** `web/src/features/public-site/data-sources.json` holds supplier texts
  verbatim; mails, files and app screens carry none.
- **Origin parity:** update the site origin in `web/src/lib/public-metadata.ts` and
  `web/src/app/layout.tsx` together.
- **Last-good bundle:** if the content symlink is missing, broken or incompatible, the server
  keeps the last valid bundle in memory (or returns 503 `Retry-After: 60` on cold start).
- **Rule verification honesty:** `checked-on.tsx` shows the earliest `readOn` across active
  register rows; quiet watcher runs never advance `readOn`, `updated` or `lastmod`.
- **Security contact renewal:** `web/public/.well-known/security.txt` carries one fixed UTC
  `Expires` under a year ahead; CI fails once `expires - now <= 60` days. The release coordinator
  owns renewal and records a calendar reminder at least 75 days before expiry so a quiet CI period
  cannot hide it. To renew: verify who reads the published `Contact` mailbox, edit `Expires` in
  `web/public/.well-known/security.txt`, release, and recheck `https://pyracast.app/.well-known/security.txt`
  for a direct `200` with `text/plain; charset=utf-8`.

## Check

- After updating `src/pyracast/plants/known_plants/known_plants.json`, run
  `node --import ./web/content-tools/register.mjs web/content-tools/licensed-plants.ts`.
- If a watcher snapshot is lost, dispatch `market-rules-watch.yml` with `dry_run` first, then
  `recover_from=YYYY-MM-DD` for the earliest unverified date.
