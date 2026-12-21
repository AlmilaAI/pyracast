# Browser app

What the private app under `/app/` decides in the browser. Code: `web/src/features/session`,
`web/src/lib/session-client.ts`, `web/src/lib/saved`, `web/public/app`.

## Entry and session

- The session answer only says who the caller is; the screen the browser picks carries no authority
  ([ARCHITECTURE.md](../ARCHITECTURE.md#tenancy-and-authorization)).
- A signed-in session is adopted only once the device's saved figures are handed over in time. Sign-out first
  records the session's end on the device, or deletes the device's store when that fails, so it never blocks.

## Installed app, worker and saved figures

- The manifest's `id`, `start_url` and `scope` stay `/app/`; changing them makes a new app on installed
  devices.
- The worker in `web/public/app/sw.js` passes every `/app/` page load to the server and answers only a load
  that failed, with saved figures or a connection notice; it reads no session and sends no API request.
- Every release serves `/app/sw.js` uncached, since an installed worker stays until an update finds another
  script. Releases keep no compatibility with open windows: a window compares its build hash against the
  uncached `/app/version/` answer when it becomes visible again (superseding any earlier request) and every
  five minutes (aborting unanswered checks after ten seconds). When a newer web build is serving, the window
  never reloads on its own: it shows one small notice with a Reload action (waiting until any open modal
  dialog closes) and loads the next in-app navigation as a full document (still letting the leave guard ask
  first for unsaved input).
- Customer accounts keep the figures of a bounded number of plants on the device (up to 104 rows per day,
  covering a 26-hour local day at 15-minute resolution); the server keeps nothing,
  nor do platform accounts or support visits. Each plant's `display_units` is persisted atomically alongside its
  saved days; the worker formats offline Forecast and Production pages in that policy and falls back to the
  offline reconnect notice rather than guessing a unit for any record missing a valid policy. Saved production
  pages render hourly and half-hour days as flat tables, render quarter-hour days as closed-by-default
  `<details class="hour-group">` blocks under `default-src 'none'`, and localize production sources in the
  reader's language (unknown keys render as `—`). Saved forecast days follow `Plant.forecast_interval_minutes`
  with `60`-minute fallback, render quarter days with gapless overlaid outage bars, swatch legend and
  daylight-open `<details class="hour-group">` blocks under `15-minute values`, and refresh when `/sites/`
  reports a changed interval. Because `/app/sw.js` is served uncached, the updated worker
  replaces the 52-row worker on navigation. A person's "off"
  mark or a session's "ended" mark refuses the copy, and a copy no signed-in start confirmed within its lifetime
  is emptied. The worker repeats both rules: change `web/src/lib/saved/store.ts` and `web/public/app/sw.js`
  together.
- Forecast pages retain the assumed state, issue basis (including `latest_usable_production_day`, shown as a
  plain line or as a stale-production notice when older than `METER_LAG_DAYS + 3` days) and committed
  `updated_at` delivered with each saved day (showing “Updated {when}” on today and later only, never on past
  days and never “Updating”). The saved list
  and plant heading isolate each name so its writing direction cannot reorder the identifiers.
  Blank names use the saved language's workspace or plant label. Forecast CSVs and comparison
  downloads name the workspace and plant with both local identifiers.
- Code removal and plant deletion show the target and consequences before confirmation. The bin,
  Undo and registration use the current purge deadline. A restore refusal refreshes the entry.
  Undo stays available during a temporary failure to load the bin. The server checks the location
  and deadline on every attempt.
- In-progress plant registration drafts (`web/src/features/portfolio/registration-draft.ts`) follow the same
  device-storage boundary: scoped by `(user_id, tenant_id, target)` and `session_tag` in `localStorage`,
  never written for platform accounts, during support visits or when device storage is turned off, and cleared
  on sign-out, session/owner change, support-visit end, device-storage off, Start over and successful submission.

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
