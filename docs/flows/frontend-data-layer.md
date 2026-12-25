# Frontend data layer

How screens read and write: `web/src/lib/api`, `web/src/lib/idempotency.ts`, `web/src/lib/leave-guard.ts`.

- Screens call the API only through the typed client in `web/src/lib/api` (CSRF and session headers, one
  retry of `session_busy`); the public language link is the one other caller. Read the session again after
  sign-in, sign-out or a password change: it carries the new tokens.
- `web/src/features/session/opening.ts` asks for the session and the language's texts before the page
  hydrates; the first render takes them over. Its code travels with every page, so it stays small.
- Query keys start with the session owner and workspace and carry no language, so accounts and workspaces
  never share cached data and a language change reads the active queries again. Polls run only in a visible
  tab.
- A write whose answer is lost shows as not confirmed; a form resending the same input reuses its idempotency
  key.
- Lint keeps colours and spacing to the design tokens, imports pointing down and route changes on the leave
  guard. Every date, time and number a person reads comes from `web/src/lib/format`.
- The forecast and the outages never wait for the plant's readings: what a screen tells from them is read
  apart, within a time limit, and `readings_unavailable` in the answer means not known, never absent.
