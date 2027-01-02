# Public KGÜP accuracy page

## Where

- `scripts/kgup_accuracy.py` — writes public sums and private evidence from an export
  (`read_export`), roster and EPDK's list; reads no database.
- `web/src/lib/kgup-accuracy-file.ts` — checks `PYRACAST_KGUP_ACCURACY` and decides for page, links,
  sitemap and proxy whether the page is open.
- `web/src/features/public-site/kgup-accuracy-page.tsx` — page. `kgup-accuracy-days.tsx` — daily chart and table.
- `web/src/lib/kgup-accuracy-metadata.ts` — both addresses.
- `tests/fixtures/kgup_accuracy.json` — invented figures of 2099 for the tests of both.

## How it works

1. Compare the current model on past days to the first KGÜP filed, whoever filed it.
2. The roster names each plant and its first day. Forecast facts determine the method, period and copy.
3. An hour counts when the sun is up by the method's daylight rule and forecast, plan and output
   exist. Missing hours are counted in the evidence, never filled.
4. Sum absolute errors per plant-hour before pooling. Daily output and both errors in Wh must
   match the monthly and overall sums across both groups. Ties count for neither side.
   Files without `days` still open without the chart. The groups follow EPDK's final YEK list.
5. Closed, both addresses return 404 without links. Missing or invalid files log once and keep them
   closed. Open, sitemap, home and method pages link them.

## Must hold

- **One set of forecasts:** the generator refuses mixed methods or rounds, a missing fact and output
  that is not settled.
- **Nobody drops out unseen:** it refuses an export without a plant or day of the roster and names
  them all.
- **Output in the dark:** a plant-day with more than a tenth of its settled energy outside daylight
  is left out for forecast and plan alike, and named in the evidence.
- **Two clocks:** the round is the hour of the weather; a low-price stop has the hour of the final
  prices: our receipt from 14:00 on or, through 2026, the [timetable](../MARKET.md#clock). Rows
  say which; the export refuses days with postponed results. Only a round after the prices is
  the last forecast before the KGÜP deadline.
- **Five plants:** refuse smaller groups, months or pooled days.
- **Public repository:** no export or evidence in git, only the sums the page shows.
- **All groups together:** a lead never stands without the other groups beside it at equal size.
- **Not issued then:** no reader may take these for forecasts of the time.
- **Figures follow the live method:** at the opening, `method` in the file is the version in
  production, and the evidence shows that every forecast was calculated after its last change.

## Check

- **Renew:** run the generator with a new export and have the sums counted again with separate code.
  Replace `web/src/features/public-site/kgup-accuracy.json` with the accepted file.
- **Close:** remove `PYRACAST_KGUP_ACCURACY` from the `web` service in `deploy/compose.yaml`; it names
  that file by its path below `web/`.
