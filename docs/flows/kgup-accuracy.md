# Public KGÜP accuracy page

The public page that compares the model forecast with the first KGÜP of licensed solar plants. It is
closed, and its figures are not in the repository.

## Where

- `scripts/kgup_accuracy.py` — writes the public sums and their private evidence from one export of
  plant-days (`read_export`), the plant roster and EPDK's list; it reads no database.
- `web/src/lib/kgup-accuracy-file.ts` — reads and checks the file named by `PYRACAST_KGUP_ACCURACY`
  and so decides for page, links, sitemap and proxy whether the page is open.
- `web/src/features/public-site/kgup-accuracy-page.tsx`, `kgup-accuracy-copy.ts` — page and copy.
- `web/src/lib/kgup-accuracy-metadata.ts` — both addresses.
- `tests/fixtures/kgup_accuracy.json` — invented figures of 2099 for the tests of both.

## How it works

1. The model forecast is computed after the day, as the present method would have run then. The
   first KGÜP is the first plan filed for the plant, whoever filed it.
2. The roster names every plant with its first day. Each plant-day of the export carries the facts
   of its forecast; method, period and the page's sentences follow from them, nobody types them.
3. An hour counts when the sun is up by the method's daylight rule and forecast, plan and output
   exist. Missing hours are counted in the evidence, never filled.
4. The page divides sums from the file, so percentages can be checked. The groups follow
   EPDK's final YEK list of the same year.
5. Closed, both addresses answer 404 and nothing links to them. A missing or implausible file keeps them
   closed and the server logs one line. Open, the sitemap and the two method pages link to them.

## Must hold

- **One set of forecasts:** the generator refuses mixed methods or rounds, a missing fact and output
  that is not settled.
- **Nobody drops out unseen:** it refuses an export without a plant or day of the roster and names
  them all.
- **Two clocks:** the round is the hour of the weather; a low-price stop has the hour of the final
  prices: our receipt from 14:00 on or, through 2026, the [timetable](../MARKET.md#clock). Rows
  say which; the export refuses days with postponed results. Only a round after the prices is
  the last forecast before the KGÜP deadline.
- **Five plants:** it refuses a group or month of fewer, too few to be sound. Nothing is hidden:
  plans and output of single plants are public at EPİAŞ.
- **Public repository:** no export or evidence in git, and no real figure before the opening.
- **All groups together:** a lead never stands without the other groups beside it at equal size.
- **Not issued then:** no reader may take these for forecasts of the time.
- **Figures follow the live method:** at the opening, `method` in the file is the version in
  production, and the evidence shows that every forecast was calculated after its last change.

## Check

- **Renew:** run the generator with a new export and have the sums counted again with separate code.
- **Open:** in one pull request add the file as `kgup-accuracy.json` in
  `web/src/features/public-site/` and set `PYRACAST_KGUP_ACCURACY` for the `web` service in
  `deploy/compose.yaml` to its path below `web/`. **Close:** remove the setting.
