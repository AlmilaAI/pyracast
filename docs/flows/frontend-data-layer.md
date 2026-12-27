# Frontend data layer

How screens read and write: `web/src/lib/api`, `web/src/lib/idempotency.ts`, `web/src/lib/leave-guard.ts`.

- Screens call the API only through the typed client in `web/src/lib/api` (CSRF and session headers, one
  retry of `session_busy`); the public language link is the one other caller. Read the session again after
  sign-in, sign-out or a password change: it carries the new tokens.
- `web/src/features/session/opening.ts` asks for the session and the language's texts before the page
  hydrates, and beside them the sign-in options or, for a browser last seen signed in, the workspaces and the
  address's plants; the first render takes them over. Its code travels with every page, so it stays small.
  A read asked beside the session carries the session tag the browser last observed: the server answers it
  only while it holds that tag, and `web/src/lib/api/lane.ts` uses the answer only for a session of that tag.
- A plant's sections, views and days change the address through the browser's history, without a request to
  the web server: the plant's layout draws them from the address, so nothing under it may read the route's
  parameters for them.
- Query keys start with the session owner and workspace and carry no language, so accounts and workspaces
  never share cached data and a language change reads the active queries again. Polls run only in a visible
  tab, and no oftener than the figures can change.
- A write whose answer is lost shows as not confirmed; a form resending the same input reuses its idempotency
  key.
- Lint keeps colours and spacing to the design tokens, imports pointing down and route changes on the leave
  guard. Every date, time and number a person reads comes from `web/src/lib/format`.
- The forecast and the outages never wait for the plant's readings: what a screen tells from them is read
  apart, within a time limit, and `readings_unavailable` in the answer means not known, never absent.
- The plant, list and workbook default to today until 08:40 local, then tomorrow.
  The list reads each plant under its page's key, one at a time because
  the server has few threads and the rate limit counts per person. The list's own poll repeats only what failed,
  is being updated or is minutes old (`web/src/lib/api/reads-in-turn.ts`).
- The file of all plants leaves the sum empty in an hour where one plant has no figure: a sum without it would be
  filed as the whole. Its first and last hours follow the rule of the [forecast email](forecast-email.md#contents),
  over all plants. A figure known to be superseded is waited for or, when nothing newer is coming, its column
  and the total say "previous forecast": the file goes into a plan.
