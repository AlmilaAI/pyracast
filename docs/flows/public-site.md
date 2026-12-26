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

## Watching for changed rules

- `.github/workflows/market-rules-watch.yml` runs `scripts/watch_market_rules.py` twice daily on GitHub
  Actions (`ubuntu-slim`, `issues: write`, no secrets). It reads Resmî Gazete (`/fihrist` over a 7-day
  sliding window including Mükerrer issues) with a plain client name. `epdk.gov.tr` refuses plain HTTP
  clients with HTTP 418 and is left alone; binding EPDK regulations and Board decisions appear in Resmî
  Gazete. To watch another public source, add a watcher function returning `Finding` records to
  `run_watch` in `scripts/watch_market_rules.py`.
- Each matching publication opens one deduplicated GitHub issue (`market-rules` label, via `gh`) with
  title, date, link, the changed clause (or a scanned-PDF notice), and the `content/rules/TR/rules.json`
  rows it may touch (or `not placed`). Any fetch error or 7-day Gazette silence exits non-zero so GitHub
  notifies of the failed run. Scheduled GitHub workflows auto-disable after 60 days without a commit.
- The script also warns 30 days before any register row's last `validUntil` without a successor, or before
  `balancing.quarterHour` enters force, so a new row is prepared before tests turn red.
- From a finding issue, a new dated row is proposed in `content/rules/TR/rules.json` (keeping the old row
  with its `validUntil`) and in `docs/MARKET.md`, a second person compares every figure with the primary
  text and the page copy follows; the `content` branch publishes both.
- `Metinlerle son karşılaştırma` (`web/src/features/public-site/checked-on.tsx`) shows the earliest
  `readOn` across non-expired versions of the register. A quiet watcher day never advances `readOn`,
  `updated`, or `lastmod`: watching the index is not a re-read of the consolidated texts.
