# Public site

The marketing, legal and market-law pages: `web/src/features/public-site`,
`web/src/lib/public-metadata.ts`, `web/src/proxy.ts`.

- A public page renders from copy held in code with no database or API call; only its language link calls
  the API.
- The front page loads the licensed directory on focus. Only the name, EIC and province are public; all three can be searched.
  The dial uses a city centre and a clear sky. All examples are independent of the selected plant's records.
  The Turkish cost example uses the rules on the price day. Revising the schedule leaves the sale unchanged.
  The two finders share one choice. Only the sign-up link for that choice saves its EIC in tab storage.
  The price chart, timeline and panorama use the page-only stylesheet in `web/public/solar/scenes.css`.
- After each renewal of `src/pyracast/plants/known_plants/known_plants.json`, run
  `node --import ./web/content-tools/register.mjs web/content-tools/licensed-plants.ts` from the root to
  refresh `web/src/features/public-site/licensed-plants.json` with the names, codes and provinces of
  licensed solar plants with a recorded production start and an EPİAŞ code.
- Guides live as Markdoc files under `content/TR/tr/<slug>.md` with dated rules in `content/rules/TR/rules.json`
  and pictures in `content/media/` (authoring reference: `content/README.md`).
  `npm --prefix web run content:build` validates them with Zod, YAML and Markdoc and writes `bundle.json`
  with its `schemaVersion`; rule references stay references so values follow the day.
- At runtime the web app combines [console rates](publishing.md#market-rates) with `bundle.json` through the `current` symlink in `PYRACAST_CONTENT_DIR`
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

## Watching for changed rules

- `.github/workflows/market-rules-watch.yml` runs `scripts/watch_market_rules.py` at 09:15 and 18:15
  Istanbul time. It reads seven calendar days of dated Resmî Gazete indexes and advertised Mükerrer
  editions. Check the log for the date, edition (M0 is the base), endpoint and elapsed time.
- A title match opens a `market-rules` issue even without an excerpt. An omnibus law needs a readable
  body. Open and closed issues count. A date needs a complete pass after that day and publication
  of every finding. A new edition or required link reopens it. Timeouts get one retry.
- Warnings retry on the next run. Investigate an open date at 18:15 six days later, older gaps,
  a total Gazette outage, or a register, publication or checkpoint failure. Missed dates catch up
  in batches of seven. A failed register read defers issue creation.
- Serialized runs use `actions: read` to restore the last dated snapshot from this workflow on main,
  including failed runs and earlier attempts of the same run. If startup fails before the first
  upload, the next run scans the missed window. Artifacts last 30 days.
- If a completed upload is lost or invalid, inspect the last intact snapshot and issues. Start
  a new dispatch with `recover_from` set to the earliest unverified date (YYYY-MM-DD). Reruns
  resume from the newest upload. Preview with `dry_run` first. A preview writes nothing.
- The script also warns 30 days before any register row's last `validUntil` without a successor, or before
  `balancing.quarterHour` enters force, so a new row is prepared before tests turn red.
- Compare each finding with the primary text. Record rates in the console and other rules on the content
  branch. Update affected guides there and keep `docs/MARKET.md` current.
- `Metinlerle son karşılaştırma` (`web/src/features/public-site/checked-on.tsx`) shows the earliest
  `readOn` across non-expired versions of the register. A quiet watcher day never advances `readOn`,
  `updated`, or `lastmod`: watching the index is not a re-read of the consolidated texts.
