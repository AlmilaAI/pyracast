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

## Watching for changed rules

- `.github/workflows/market-rules-watch.yml` runs `scripts/watch_market_rules.py` twice daily on GitHub
  Actions (`ubuntu-slim`, `issues: write`, no secrets). It reads public pages with a plain client name:
  Resmî Gazete (`/fihrist` over a 7-day sliding window including Mükerrer issues), EPİAŞ announcements
  (`wp-json/wp/v2/posts`), and TEİAŞ announcements (`/duyurular`). `epdk.gov.tr` refuses plain HTTP clients
  with HTTP 418 and is left alone; binding EPDK regulations and Board decisions are caught in Resmî Gazete.
- Each matching publication opens one deduplicated GitHub issue (`market-rules` label) with title, date,
  link, the changed clause (or a scanned-PDF notice), and the `web/src/lib/market-rules.ts` rows it may
  touch. Any source error, empty feed, or 7-day Gazette silence opens or updates an open health issue and
  fails the workflow run. Scheduled GitHub workflows auto-disable after 60 days without a repository commit.
- The script also warns 30 days before any register row's last `validUntil` without a successor, or before
  `balancing.quarterHour` enters force, so a new row is prepared before tests turn red.
- From a finding issue, an agent proposes the new dated row in `web/src/lib/market-rules.ts` (keeping the
  old row with its `validUntil`) and any matching change in `docs/MARKET.md`, the other model family
  compares every figure against the primary text, page copy and tests follow, and CI releases the update.
- `Metinlerle son karşılaştırma` (`web/src/features/public-site/checked-on.tsx`) shows the earliest
  `readOn` among non-expired versions of the rules that page cites. A quiet watcher day never advances
  `readOn`, `updated`, or `lastmod`: index watching checks for new notices and is not a re-read of the
  consolidated texts.
