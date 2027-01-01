# Public KGÜP accuracy page

The public page that compares the model forecast with the first KGÜP of licensed solar plants.

## Where

- `scripts/kgup_accuracy.py` — writes public sums and private evidence from an export
  (`read_export`), roster and EPDK's list; reads no database.
- `web/src/lib/kgup-accuracy-file.ts` — checks `PYRACAST_KGUP_ACCURACY` and decides for page, links,
  sitemap and proxy whether the page is open.
- `web/src/features/public-site/kgup-accuracy-page.tsx`, `kgup-accuracy-copy.ts` — page and copy.
- `web/src/lib/kgup-accuracy-metadata.ts` — both addresses.
- `tests/fixtures/kgup_accuracy.json` — invented figures of 2099 for the tests of both.

## How it works

1. The model forecast is computed after the day as the present method would have run. The first
   KGÜP is the first plan filed, whoever filed it.
2. The roster names each plant and its first day. Each exported plant-day carries its forecast
   facts; method, period and page sentences follow from them. The page leads with the
   result over all plants; the linked method pages say how past days are computed.
3. An hour counts when the sun is up by the method's daylight rule and forecast, plan and output
   exist. Missing hours are counted in the evidence, never filled.
4. The page divides sums from the file, so percentages can be checked. The groups follow
   EPDK's final YEK list of the same year.
5. Closed, both addresses return 404 with no links; a missing or implausible file keeps them closed
   and logs one line. Open, sitemap, home and method pages link them.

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
- **Five plants:** it refuses a group or month of fewer, too few to be sound. Nothing is hidden:
  plans and output of single plants are public at EPİAŞ.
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
