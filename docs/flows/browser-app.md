# Browser app

What the private app under `/app/` decides in the browser. Code: `web/src/features/session`,
`web/src/lib/session-client.ts`, `web/src/lib/saved`, `web/public/app`.

## Entry and session

- The session answer only says who the caller is; the screen the browser picks carries no authority
  ([ARCHITECTURE.md](../ARCHITECTURE.md#tenancy-and-authorization)).
- A signed-in session is adopted only once the device's saved figures are handed over in time. Sign-out, and
  a confirmed signed-out read for an older copy, record the session's end on the device (or delete the store
  when that fails) without blocking.

## Installed app, worker and saved figures

- The manifest's `id`, `start_url` and `scope` stay `/app/`; changing them makes a new app on installed
  devices.
- The worker in `web/public/app/sw.js` passes every `/app/` page load to the server and answers only a load
  that failed, with saved figures or a connection notice; it reads no session and sends no API request.
- Every release serves `/app/sw.js` uncached, since an installed worker stays until an update finds another
  script. Releases keep no compatibility with open windows: a window never reloads on its own, and once it
  has seen a newer build, its next in-app navigation loads a full document after the leave guard asked about
  unsaved input. A plant section whose code left with the old release loads the new one in full as it is
  opened.
- Only customer accounts keep figures on the device, for a bounded number of plants; the server keeps nothing,
  nor do platform accounts or support visits. Keeping starts automatically when the app opens in standalone
  display mode, including on iOS. A browser tab needs an explicit on choice in Account settings. A tab
  clears an older copy without that choice. The worker checks display mode in the window before showing
  an installed-only copy and honours the account's off choice and session-end marks. The worker cannot
  detect display mode on a navigation, so a copy without browser opt-in first gets a notice with one
  hashed script to check the window. Saved page responses contain no scripts. A copy no signed-in
  start confirmed within its lifetime is emptied. Change `web/src/lib/saved/store.ts` and
  `web/public/app/sw.js` together.
- A saved record without valid units shows the connection notice, never a guessed unit. A saved past day never
  shows an update time, and a stale-production notice names the latest usable day.
- In-progress plant registration drafts (`web/src/features/portfolio/registration-draft.ts`) follow the same
  device-storage boundary: scoped by `(user_id, tenant_id, target)` and `session_tag` in `localStorage`,
  never written for platform accounts, during support visits or when device storage is turned off, and cleared
  on sign-out, document start for other owners or sessions, session/owner change, support-visit end,
  device-storage off, Start over and successful submission.
  Tabs share one draft per target: the last change is kept, only the tab that holds it clears it, and the
  other tab asks before leaving.

## Operator steps

- Check a release that touches the manifest, the worker, saved figures or sign-in by hand on Edge, Chrome
  (Android) and Safari: install, sign in inside the window, go offline and back, remove figures, sign out.
- Withdraw offline reading alone by setting the switch in `web/src/lib/saved/feature.ts` to false and serving
  the worker without its reader; documents then delete the copy at start. Keep that for the absolute session
  limit in `src/pyracast/settings.py`, since a window of the old build can save figures until its session
  ends.
- Withdraw the worker in one release that only moves `web/public/app/sw.js` into `web/testing/` as
  `sw-previous.js`, copies `web/testing/sw-withdraw.js` to `web/public/app/sw.js`, removes
  `web/src/lib/worker-registration.tsx` and its use in `web/src/app/app/layout.tsx`, and sets the switch in
  `web/src/lib/saved/feature.ts` to false; `npm run test:production` proves it.
- Roll back a faulty worker change by reverting it, never with an older image or by removing the worker.
