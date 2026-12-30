# Frontend data layer

How screens fetch, cache, mutate, poll and export data in `/app/`. Shared CSRF and session
rules live in [ARCHITECTURE.md](../ARCHITECTURE.md#authentication-and-sessions).

## Where

- `web/src/lib/api/` — typed client (`client.ts`, one retry of `session_busy`), query wrapper
  (`query.ts`), opening lane (`lane.ts`), sequential list polling (`reads-in-turn.ts`).
- `web/src/features/session/opening.ts` — pre-hydration session, messages and workspace reads.
- `web/src/lib/idempotency.ts`, `web/src/lib/leave-guard.ts`, `web/src/lib/format/` — write
  idempotency, unsaved-input guards and locale formatting.
- `web/src/features/portfolio/tomorrow-sheet.ts` — client-side multi-plant tomorrow sheet.
- `web/src/features/portfolio/portfolio-export-panel.tsx`, `portfolio-export-model.ts` —
  server-side portfolio CSV/XLSX downloads (`sendDownload`) and Power Query feed-token UI.
- `web/src/features/workspace/quick-switcher.tsx`, `quick-switcher-model.ts` — workspace/plant
  quick switcher over cached lists.
- `web/src/features/forecast/panel/filed-plan-dialog.tsx`, `filed-plan-model.ts` — lazy
  Forecast dialog for recording or correcting a plant's first KGÜP in Pyracast.

## How it works

1. Screens call the API exclusively through `web/src/lib/api` (the public language link is the
   sole exception) and re-read `/api/session/` after sign-in, sign-out or password change.
2. `opening.ts` prefetches session, language texts and (when last seen signed in) workspaces
   and sites before hydration. Parallel reads carry the last observed session tag; the server
   answers only while the tag matches, and `lane.ts` discards mismatched answers.
3. Plant sections, views and days update the URL via browser history without a web-server
   request; plant layouts derive state from the URL rather than route parameters.
4. Portfolio exports exist in two forms: `tomorrow-sheet.ts` builds a client-side tomorrow
   sheet across plants, while `portfolio-export-panel.tsx` downloads server-rendered
   `/api/tenants/<id>/portfolio.{csv,xlsx}` exports and manages `PortfolioFeedToken` feeds
   ([production-values.md](production-values.md)). Pure client models
   (`web/src/features/forecast/worst-interval.ts`,
   `web/src/features/production/sunrise-test-model.ts`) derive display cues without extra
   requests.

## Must hold

- **Cache isolation:** query keys start with session owner and workspace and omit language, so
  accounts/workspaces never share cached data and a language switch refetches active queries.
  `quick-switcher.tsx` reuses these cached workspace and site queries.
- **Polling and rate budgets:** polls run only in a visible tab and no faster than data can
  change. The plant list reads tomorrow sequentially (`reads-in-turn.ts`) under each plant's
  own key, retrying only failed, updating or stale items to respect server concurrency and
  per-user throttles.
- **Non-blocking readings:** forecast and outage views read meter-derived hints separately with
  a timeout; `readings_unavailable` means unknown, never absent.
- **Write safety:** lost answers display as unconfirmed; retries with identical input reuse the
  idempotency key. Keep `opening.ts` small (it ships on every page). Lint enforces design
  tokens, downward imports and `leave-guard.ts`; format all dates/numbers via
  `web/src/lib/format`.
- **Client tomorrow-sheet honesty:** leave any hour's sum blank when one plant lacks a figure,
  span the same first/last hours as [forecast-email.md](forecast-email.md), and wait for
  superseded figures or label both the column and total "previous forecast".
- **Forecast filed-plan recording:** never poll `filed-plan/` on page load; freeze the visible
  forecast or trial on open, read fresh `GET filed-plan/?date=…` once, submit with
  `expected_revision` (retaining draft on `409` and retrying only the identical payload when
  unconfirmed), and cancel any older in-flight forecast poll before reloading the single
  Forecast query. Reference precedence and filing eligibility remain in
  [forecast-and-comparison.md](forecast-and-comparison.md).
