# Browser app

Client-side session handover, service worker, offline saved figures and browser storage under
`/app/`.

## Where

- `web/src/features/session/app-root.tsx` — session adoption and build-change navigation.
- `web/src/lib/session-client.ts` — session reads and sign-out propagation.
- `web/src/lib/saved/store.ts`, `web/src/lib/saved/feature.ts` — offline figure storage and
  kill switch.
- `web/public/app/sw.js` — offline fallback service worker (change together with `store.ts`).
- `web/src/features/portfolio/registration-draft.ts` — `localStorage` onboarding drafts.
- `web/src/lib/chosen-plant.ts` — tab-scoped chosen-plant handoff (`pyracast.chosenPlant`,
  `pyracast.chosenPlantName`).

## How it works

1. The session response identifies the caller only; screen routing carries no authority
   ([ARCHITECTURE.md](../ARCHITECTURE.md#tenancy-and-authorization)).
2. A signed-in session is adopted after saved figures hand over in time. Sign-out (or a
   confirmed signed-out read) records session end on the device or deletes the store without
   blocking.
3. `web/public/app/sw.js` passes every `/app/` navigation to the server and answers only
   failed loads with saved figures or a connection notice; it reads no session, sends no
   API calls and excludes `/app/proof` and `/app/proof/` (`web/src/app/app/proof/route.ts`,
   served outside `AppRoot`) from navigation and saved-display fallbacks. Deploy this worker
   before sharing `/app/proof/` links so existing devices update off the older fallback.
4. Every release serves `/app/sw.js` uncached. Open windows never auto-reload; once a newer
   build is seen, the next in-app navigation loads a full document after the leave guard checks
   unsaved input.
5. Choosing a plant on the public site stores its EIC and name in `sessionStorage` via
   `web/src/lib/chosen-plant.ts` (or via `?plant=<eic>` in `web/src/features/auth/auth.tsx`)
   and consumes it once in the portfolio. An empty or invalid `plant` clears the stored one.

## Must hold

- **Manifest stability:** `id`, `start_url` and `scope` stay `/app/`; changing them creates a
  duplicate installed app on devices.
- **Device storage boundary:** only customer accounts store offline figures or registration
  drafts — never platform accounts, support visits, or when device storage is off. Offline
  saving starts automatically in standalone/installed mode (including iOS) and requires opt-in
  in a browser tab; stale or unconfirmed copies clear automatically.
- **Saved-page safety:** saved figure responses contain no scripts; for non-opt-in copies the
  worker first serves a connection notice carrying one hashed script to check display mode.
  Missing units show the connection notice, never a guessed unit; saved past days hide update
  times.
- **Registration drafts:** scoped in `localStorage` by `(user_id, tenant_id, target)` and
  `session_tag`; cleared on sign-out, owner/session change, support-visit end, storage off,
  Start over and submission. Tabs share one draft per target.

## Check

- Manual browser check (Edge, Chrome Android, Safari) on manifest/worker/saved/sign-in
  changes: install, sign in, go offline and back, clear figures, sign out.
- **Withdraw offline reading only:** set `web/src/lib/saved/feature.ts` to `false` and serve
  the worker without its reader; keep for the absolute session limit in
  `src/pyracast/settings.py`.
- **Withdraw the worker:** in one release move `web/public/app/sw.js` into `web/testing/` as
  `sw-previous.js`, copy `web/testing/sw-withdraw.js` to `web/public/app/sw.js`, remove `web/src/lib/worker-registration.tsx` and its use in `web/src/app/app/layout.tsx`,
  set `feature.ts` to `false`, and verify with `npm run test:production`.
- **Rollback:** revert faulty worker commits — never roll back via an older image or by
  deleting `sw.js`.
