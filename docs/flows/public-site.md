# Public site

Marketing, legal, calculator and market-law pages served without database or API reads (except
the language link).

## Where

- `web/src/features/public-site/site-shell.tsx`, `home-page.tsx`, `plant-finder.tsx` — shared
  shell, hero sun-dial and licensed plant finder.
- `web/src/app/not-found.tsx` — bilingual 404 shell.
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
- `scripts/watch_market_rules.py`, `.github/workflows/market-rules-watch.yml` — Resmî Gazete
  rule watcher.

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
3. Home finders share selection and load `web/src/features/public-site/licensed-plants.json`
   (public name, EIC, province) on focus. Sign-up passes EIC and name through
   `web/src/lib/chosen-plant.ts` and `?plant=<eic>` to `web/src/features/auth/auth.tsx`.
   `web/src/features/public-site/hour-cost.ts` requires the example
   day's [settlement rules](../MARKET.md#what-an-error-costs).
   The home story rounds each figure by itself, as its calculator does; a sum may differ by 1 TL.
4. `.github/workflows/market-rules-watch.yml` runs `scripts/watch_market_rules.py` twice daily
   to scan Resmî Gazete indexes and Mükerrer editions, opening `market-rules` issues for
   matches and warning ahead of expiring `validUntil` rows or `balancing.quarterHour`.

## Must hold

- **NotFound preload hazard:** `web/src/app/not-found.tsx` MUST pass `includeMotion={false}` to
  `SiteShell` (`web/src/features/public-site/site-shell.tsx`): Next.js serializes `NotFound`
  into every route's RSC payload and would otherwise emit an unused `/solar/motion.css` preload
  on `/app/`. (`scenes.css`, `motion.css` and `guides.css` live under `web/public/solar/`.)
- **Language vs visitor location:** path decides page language; `web/src/proxy.ts` overwrites
  any client language header and redirects `/` to `/tr/` only on cookie or `Accept-Language`
  (never by country or IP location). `home-page.tsx` reads Cloudflare visitor location headers
  (`cf-ipcountry`, `cf-region`, `cf-ipcity`, `cf-iplatitude`, `cf-iplongitude`, `cf-timezone`;
  an unusable city falls back to the country's default place) solely to initialize the hero
  solar scene's sky and sun path, without storing or logging visitor location.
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

- `web/tests/home-story.spec.ts` checks settlements and fallbacks.
- After updating `src/pyracast/plants/known_plants/known_plants.json`, run
  `node --import ./web/content-tools/register.mjs web/content-tools/licensed-plants.ts`.
- If a watcher snapshot is lost, dispatch `market-rules-watch.yml` with `dry_run` first, then
  `recover_from=YYYY-MM-DD` for the earliest unverified date.
