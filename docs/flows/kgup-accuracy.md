# Public KGÜP accuracy page

The public page that compares the model forecast with the first KGÜP of licensed solar plants, how
its figures are made, and how it opens. It is closed and its figures are not in the repository.

## Where

- `scripts/kgup_accuracy.py` — writes the public sums and their private evidence from one export of
  plant-days (`read_export`), the plant roster and EPDK's list; it reads no database.
- `web/src/lib/kgup-accuracy-file.ts` — reads the one file of figures the page shows, by the path in
  `PYRACAST_KGUP_ACCURACY`. Unset, or without a readable file there, the page is closed.
- `web/src/features/public-site/kgup-accuracy-page.tsx`, `kgup-accuracy-copy.ts` — page and copy.
- `web/src/lib/kgup-accuracy-metadata.ts` — both addresses.
- `tests/fixtures/kgup_accuracy.json` — invented figures of 2099 for the tests of generator and page;
  outside the web image.

## How it works

1. The model forecast is computed after the day, as the present method would have run then. The
   first KGÜP is the first plan filed for the plant, whoever filed it.
2. Each plant-day of the export carries the facts of its forecast: method, round, issue, outages and
   low-price stops laid on it, whether it learned from settled output and whether its weather is shown
   to have arrived in time. Method, period and the page's sentences on these facts follow from them;
   nobody types them.
3. An hour counts when the sun is up by the method's own daylight rule and forecast, plan and output
   all exist. Missing hours are left out and counted in the evidence, never filled.
4. The page divides sums from the file, so every percentage can be checked against it. The two
   groups follow EPDK's final YEK list of the same year.
5. While closed, both addresses answer 404 and nothing links to them. Open, they join the sitemap
   and the two method pages link to them.

## Must hold

- **One set of forecasts:** the generator refuses mixed methods or rounds, a round at or after the
  hour plans are due, a missing fact, a missing day and output that is not settled.
- **Later than the prices:** a forecast made after the day-ahead prices are final is called the last
  one before the KGÜP deadline; the page claims nothing for mails or offers sent earlier. A stop
  called before those prices is refused.
- **No real figure before the opening:** the repository is public, so no commit holds one earlier.
- **Five plants:** the generator refuses a file in which any group and month, or its difference from
  the previous edition, rests on fewer than five plants.
- **Private files:** the export and the evidence hold single plants and stay out of git.
- **All groups together:** a lead never stands without the other groups beside it at equal size.
- **Not issued then:** beside the figures the page asks what the present model would have forecast;
  no reader may take these for forecasts given at the time.
- **Figures follow the live method:** when the page opens, `method` in the file is the version in
  production, and the evidence shows that every forecast was calculated after the release that last
  changed it.

## Check

- **Renew:** run the generator with a new `--export` and the `--previous` evidence, and have the sums
  counted again with separate code before landing.
- **Open:** in one pull request add the generated file as `kgup-accuracy.json` in
  `web/src/features/public-site/`, which the build then takes into the image, and
  `PYRACAST_KGUP_ACCURACY: src/features/public-site/kgup-accuracy.json` to the `web` service's
  `environment` in `deploy/compose.yaml`; land and release. **Close:** remove the setting the same way.
