import { eu15Path } from "@/lib/eu15-metadata";
import { forecastFilePath } from "@/lib/forecast-file-metadata";
import { methodologyPath } from "@/lib/methodology-metadata";
import { publicPath } from "@/lib/public-metadata";
import { signUpPath } from "@/lib/sign-up-path";
import {
    timestampAlignmentPath,
    timestampAlignmentSources,
    timestampAlignmentStructuredGraph,
    timestampAlignmentUpdated,
} from "@/lib/timestamp-alignment-metadata";
import { GuideReadingProgress } from "./guide-reading-progress";
import { TimestampAlignmentStage } from "./instruments/timestamp-alignment/stage";
import styles from "./instruments/timestamp-alignment/page.module.css";
import { SiteShell } from "./site-shell";
import { StructuredData } from "./structured-data";

const tocItems = [
    { id: "sunrise-test", title: "Interactive Sunrise Test" },
    {
        id: "why-daily-totals-miss-shifts",
        title: "Why daily MWh misses shifts",
    },
    { id: "midday-counterexample", title: "The midday-only counterexample" },
    { id: "dst-transitions", title: "23h & 25h DST transition days" },
    { id: "platform-conventions", title: "Data source timestamp conventions" },
    { id: "caveats", title: "When night energy is not a bug" },
    { id: "before-a-benchmark", title: "Pre-benchmark checklist" },
];

export function TimestampAlignmentPage() {
    return (
        <>
            <link
                rel="preload"
                href="/solar/dm.woff2"
                as="font"
                type="font/woff2"
                crossOrigin="anonymous"
            />
            <link
                rel="preload"
                href="/solar/nr.woff2"
                as="font"
                type="font/woff2"
                crossOrigin="anonymous"
            />
            <StructuredData data={timestampAlignmentStructuredGraph()} />
            <SiteShell
                language="en"
                page="guide"
                currentPath={timestampAlignmentPath}
                languageHref={`${publicPath("tr", "home")}?language=tr`}
                adaptiveSurface={false}
            >
                <main
                    id="main-content"
                    tabIndex={-1}
                    className={styles.page}
                    data-instrument-page=""
                >
                    <GuideReadingProgress />
                    <nav className={styles.bar} aria-label="Page navigation">
                        <a href={publicPath("en", "home")}>← Back to home</a>
                        <details>
                            <summary>On this page</summary>
                            <ol>
                                {tocItems.map(({ id, title }) => (
                                    <li key={id}>
                                        <a href={`#${id}`}>{title}</a>
                                    </li>
                                ))}
                            </ol>
                        </details>
                    </nav>

                    <div className={styles.lead}>
                        <header>
                            <h1>
                                The Sunrise Test: catching interval-end,
                                timezone, and{" "}
                                <em>DST bugs in solar meter data.</em>
                            </h1>
                            <div className={styles.date}>
                                <span>
                                    Updated{" "}
                                    <time dateTime={timestampAlignmentUpdated}>
                                        29 December 2026
                                    </time>
                                </span>
                                <span>
                                    Interval start vs end · True 23h/25h DST ·
                                    Pre-benchmark QA
                                </span>
                            </div>
                            <p>
                                A solar meter export shifted by one hour still
                                sums to the exact same daily MWh—so daily total
                                checks pass with <strong>0.0% error</strong>{" "}
                                while hourly ramp error quietly doubles or
                                triples. Plotting clear-day metered power
                                against astronomical sunrise and sunset catches
                                most interval-end, UTC-offset, and DST bugs in
                                60 seconds. Just as important: passing a
                                single-day check only shows no quarter-hour
                                midpoint exceeded the dark-hour threshold (50 kW
                                here)—it proves neither literally zero night
                                output nor{" "}
                                <strong>
                                    that your timestamps are aligned
                                </strong>
                                .
                            </p>
                        </header>
                    </div>

                    <TimestampAlignmentStage />

                    <div className={styles.reading}>
                        <nav
                            aria-label="On this page"
                            className={styles.contents}
                        >
                            <strong>On this page</strong>
                            <ol>
                                {tocItems.map(({ id, title }) => (
                                    <li key={id}>
                                        <a href={`#${id}`}>{title}</a>
                                    </li>
                                ))}
                            </ol>
                        </nav>

                        <article>
                            <section id="why-daily-totals-miss-shifts">
                                <h2>
                                    Why daily MWh totals miss a 1-hour shift
                                </h2>
                                <p>
                                    Comparing daily MWh sums against an inverter
                                    portal or invoice catches missing rows and
                                    kW-vs-MW mistakes, yet is blind to time
                                    shifts: moving every interval 30–60 minutes
                                    earlier or later inside a day leaves the
                                    daily total identical.
                                </p>
                                <ul>
                                    <li>
                                        <strong>
                                            Interval-end parsed as
                                            interval-start:
                                        </strong>{" "}
                                        Labelling <code>09:00–10:00</code>{" "}
                                        generation as <code>10:00</code> shifts
                                        the series +60 min (+15 min on
                                        quarter-hour data) when ingested as
                                        interval-start, pushing clear-day output
                                        past sunset.
                                    </li>
                                    <li>
                                        <strong>
                                            UTC or fixed standard time parsed as
                                            local clock:
                                        </strong>{" "}
                                        A logger in UTC or winter-only CET
                                        (+01:00) exported without offsets shifts
                                        1–2 h earlier in CEST (+02:00), pushing
                                        morning output ahead of sunrise.
                                    </li>
                                </ul>
                            </section>

                            <section id="midday-counterexample">
                                <h2>
                                    The midday-only counterexample: why passing
                                    the sunrise check is not proof
                                </h2>
                                <p>
                                    The Sunrise Test is a fast falsification
                                    filter, not a mathematical proof of
                                    alignment. Whenever a plant only produces
                                    well inside astronomical daylight—because of
                                    horizon shading, tracker stowing, morning
                                    fog, partial-day curtailment, or a narrow
                                    midday window—an entire ±60 minute shift can
                                    stay inside the daylight window and trigger{" "}
                                    <strong>zero dark-hour leakage</strong>.
                                </p>

                                <div
                                    className={styles.tableWrap}
                                    role="region"
                                    aria-labelledby="midday-table-caption"
                                >
                                    <table
                                        className={styles.dataTable}
                                        data-testid="midday-table"
                                    >
                                        <caption id="midday-table-caption">
                                            Synthetic Berlin 21 June 2026 (10 MW
                                            AC, 18 hourly intervals overlapping
                                            daylight 04:43–21:33 CEST):
                                            midday-only meter curve
                                            (08:00–17:00, [2, 4, 6, 8, 10, 8, 6,
                                            4, 2] MW = 50.0 MWh) scored against
                                            a fixed 0.82× forecast
                                        </caption>
                                        <thead>
                                            <tr>
                                                <th scope="col">Meter shift</th>
                                                <th scope="col">
                                                    Daily energy (error)
                                                </th>
                                                <th scope="col">
                                                    Dark-hour leak
                                                </th>
                                                <th scope="col">
                                                    Daylight nMAE
                                                </th>
                                                <th scope="col">
                                                    Single-day check
                                                </th>
                                            </tr>
                                        </thead>
                                        <tbody>
                                            <tr>
                                                <th scope="row">0 min</th>
                                                <td data-label="Daily energy (error)">
                                                    50.0 MWh (0.0%)
                                                </td>
                                                <td data-label="Dark-hour leak">
                                                    0.00 MWh (0q)
                                                </td>
                                                <td data-label="Daylight nMAE">
                                                    5.00%
                                                </td>
                                                <td data-label="Single-day check">
                                                    Passes (aligned)
                                                </td>
                                            </tr>
                                            <tr>
                                                <th scope="row">±15 min</th>
                                                <td data-label="Daily energy (error)">
                                                    50.0 MWh (0.0%)
                                                </td>
                                                <td data-label="Dark-hour leak">
                                                    0.00 MWh (0q)
                                                </td>
                                                <td data-label="Daylight nMAE">
                                                    5.16%
                                                </td>
                                                <td data-label="Single-day check">
                                                    Passes (still shifted)
                                                </td>
                                            </tr>
                                            <tr>
                                                <th scope="row">±30 min</th>
                                                <td data-label="Daily energy (error)">
                                                    50.0 MWh (0.0%)
                                                </td>
                                                <td data-label="Dark-hour leak">
                                                    0.00 MWh (0q)
                                                </td>
                                                <td data-label="Daylight nMAE">
                                                    6.02%
                                                </td>
                                                <td data-label="Single-day check">
                                                    Passes (still shifted)
                                                </td>
                                            </tr>
                                            <tr>
                                                <th scope="row">±60 min</th>
                                                <td data-label="Daily energy (error)">
                                                    50.0 MWh (0.0%)
                                                </td>
                                                <td data-label="Dark-hour leak">
                                                    0.00 MWh (0q)
                                                </td>
                                                <td data-label="Daylight nMAE">
                                                    10.11%
                                                </td>
                                                <td data-label="Single-day check">
                                                    Passes (still shifted)
                                                </td>
                                            </tr>
                                        </tbody>
                                    </table>
                                </div>

                                <aside
                                    className={styles.callout}
                                    aria-labelledby="counterexample-takeaway"
                                >
                                    <strong id="counterexample-takeaway">
                                        Engineering takeaway
                                    </strong>
                                    <p>
                                        Zero dark-hour energy and a 0.0% daily
                                        MWh mismatch do not prove timestamp
                                        alignment. In the worked case above, a
                                        60-minute shift doubles capacity-based
                                        daylight nMAE from 5.00% to 10.11% while
                                        passing every single-day dark-hour
                                        check. Always confirm alignment across
                                        multiple clear days by checking solar
                                        noon symmetry and multi-day phase
                                        correlation, not a single day’s dark
                                        tail alone.
                                    </p>
                                </aside>
                            </section>

                            <section id="dst-transitions">
                                <h2>
                                    Why 23-hour and 25-hour DST days break naive
                                    scripts
                                </h2>
                                <p>
                                    Assuming every local day has 24 hours (96
                                    quarters) corrupts European series twice a
                                    year:
                                </p>
                                <ul>
                                    <li>
                                        <strong>
                                            Spring-forward (23 h / 92 quarters):
                                        </strong>{" "}
                                        On <strong>29 March 2026</strong> in{" "}
                                        <code>Europe/Berlin</code>, clocks jump{" "}
                                        <code>01:59 +01:00 → 03:00 +02:00</code>
                                        . Forcing 24 rows inserts a phantom hour
                                        or pulls in the next day.
                                    </li>
                                    <li>
                                        <strong>
                                            Fall-back (25 h / 100 quarters):
                                        </strong>{" "}
                                        On <strong>25 October 2026</strong> in{" "}
                                        <code>Europe/Berlin</code>, local{" "}
                                        <code>02:00–03:00</code> repeats (
                                        <code>+02:00</code> then{" "}
                                        <code>+01:00</code>). Bare wall-clock
                                        keys overwrite or double an hour.
                                    </li>
                                    <li>
                                        <strong>
                                            Permanent-offset zones (24 h / 96
                                            quarters):
                                        </strong>{" "}
                                        <code>Europe/Istanbul</code> (UTC+3
                                        year-round) never changes length;
                                        applying EU DST rules shifts Turkish
                                        meters by 1 h for half the year.
                                    </li>
                                </ul>
                                <p>
                                    Store explicit ISO-8601 offsets (or UTC{" "}
                                    <code>start</code>/<code>end</code>{" "}
                                    instants) and derive local market days only
                                    at settlement boundaries.
                                </p>
                            </section>

                            <section id="platform-conventions">
                                <h2>
                                    Timestamp conventions across solar data
                                    sources
                                </h2>
                                <p>
                                    Solar forecasting pipelines routinely join
                                    weather APIs, irradiance models, market
                                    settlement downloads, and SCADA historians.
                                    Each system uses its own timestamp edge and
                                    timezone convention—verify every feed rather
                                    than assuming two exports share a clock:
                                </p>

                                <div
                                    className={styles.tableWrap}
                                    role="region"
                                    aria-labelledby="conventions-table-caption"
                                >
                                    <table
                                        className={styles.dataTable}
                                        data-testid="conventions-table"
                                        data-layout="prose"
                                    >
                                        <caption id="conventions-table-caption">
                                            Verified timestamp conventions and
                                            verification rules across common
                                            solar data sources
                                        </caption>
                                        <thead>
                                            <tr>
                                                <th scope="col">Data source</th>
                                                <th scope="col">
                                                    Interval label &amp;
                                                    timezone rule
                                                </th>
                                                <th scope="col">
                                                    What to verify before
                                                    joining
                                                </th>
                                            </tr>
                                        </thead>
                                        <tbody>
                                            <tr>
                                                <th scope="row">Open-Meteo</th>
                                                <td data-label="Interval label & timezone rule">
                                                    Hourly solar radiation
                                                    variables represent the
                                                    preceding-hour mean
                                                    (interval-end label);
                                                    instantaneous variables are
                                                    separate.
                                                </td>
                                                <td data-label="What to verify before joining">
                                                    Do not treat preceding-hour
                                                    radiation means and
                                                    instantaneous fields as the
                                                    same time alignment; check
                                                    the requested{" "}
                                                    <code>timezone</code>{" "}
                                                    parameter.
                                                </td>
                                            </tr>
                                            <tr>
                                                <th scope="row">Solcast</th>
                                                <td data-label="Interval label & timezone rule">
                                                    Typically period mean values
                                                    labelled by{" "}
                                                    <code>period_end</code>.
                                                </td>
                                                <td data-label="What to verify before joining">
                                                    Confirm the{" "}
                                                    <code>period</code> duration
                                                    (PT15M, PT30M, PT60M) and
                                                    shift to interval-start if
                                                    your meter table is
                                                    start-labelled.
                                                </td>
                                            </tr>
                                            <tr>
                                                <th scope="row">PVsyst</th>
                                                <td data-label="Interval label & timezone rule">
                                                    Period start timestamps
                                                    following standard (winter)
                                                    time rules.
                                                </td>
                                                <td data-label="What to verify before joining">
                                                    Verify project time-shift
                                                    parameters and note that
                                                    standard time does not jump
                                                    for summer DST.
                                                </td>
                                            </tr>
                                            <tr>
                                                <th scope="row">
                                                    ENTSO-E Transparency
                                                    Platform
                                                </th>
                                                <td data-label="Interval label & timezone rule">
                                                    API responses return UTC
                                                    timestamps; local market day
                                                    boundaries are separate.
                                                </td>
                                                <td data-label="What to verify before joining">
                                                    Map UTC intervals onto each
                                                    dataset’s regional
                                                    publishing or delivery-day
                                                    timezone (regional rules
                                                    vary beyond CET/CEST) using
                                                    an IANA timezone database.
                                                </td>
                                            </tr>
                                            <tr>
                                                <th scope="row">EPİAŞ</th>
                                                <td data-label="Interval label & timezone rule">
                                                    Start-of-hour labelling
                                                    (e.g.{" "}
                                                    <code>10:00+03:00</code> for
                                                    10:00–11:00) is observed
                                                    internally; not explicitly
                                                    guaranteed by the API
                                                    schema.
                                                </td>
                                                <td data-label="What to verify before joining">
                                                    Confirm on clear days in{" "}
                                                    <code>Europe/Istanbul</code>{" "}
                                                    (permanent UTC+3) rather
                                                    than relying on undocumented
                                                    field names.
                                                </td>
                                            </tr>
                                            <tr>
                                                <th scope="row">
                                                    SCADA &amp; inverter exports
                                                </th>
                                                <td data-label="Interval label & timezone rule">
                                                    No universal rule—varies by
                                                    logger, portal, and export
                                                    template.
                                                </td>
                                                <td data-label="What to verify before joining">
                                                    Verify timestamp edge
                                                    (start, end, or midpoint),
                                                    clock zone (UTC, fixed
                                                    standard, or local DST), and
                                                    whether values are kW power
                                                    or kWh energy per export
                                                    format.
                                                </td>
                                            </tr>
                                        </tbody>
                                    </table>
                                </div>
                            </section>

                            <section id="caveats">
                                <h2>
                                    When dark-hour readings are not a timestamp
                                    bug
                                </h2>
                                <p>
                                    Before shifting a meter file over dark-hour
                                    energy, rule out five physical causes:
                                </p>
                                <ul>
                                    <li>
                                        <strong>
                                            Co-located battery storage (BESS):
                                        </strong>{" "}
                                        Post-sunset discharge through a shared
                                        revenue meter creates legitimate night
                                        export.
                                    </li>
                                    <li>
                                        <strong>
                                            Co-located non-solar generation:
                                        </strong>{" "}
                                        Wind, biomass, or CHP sharing one grid
                                        connection generates through the night.
                                    </li>
                                    <li>
                                        <strong>
                                            Missing intervals and roll-ups:
                                        </strong>{" "}
                                        Telemetry gaps followed by an
                                        accumulated register dump can place
                                        daylight MWh on a late timestamp.
                                    </li>
                                    <li>
                                        <strong>Terrain or row shading:</strong>{" "}
                                        Horizon shading clips morning/evening
                                        output inside daylight, creating the
                                        same blind spot as the midday-only
                                        counterexample.
                                    </li>
                                    <li>
                                        <strong>
                                            Auxiliary night load / standby draw:
                                        </strong>{" "}
                                        Inverter or transformer standby draw
                                        with flipped signs or absolute values
                                        looks like small dark-hour generation.
                                    </li>
                                </ul>
                            </section>

                            <section id="before-a-benchmark">
                                <h2>
                                    Pre-benchmark checklist before a 30-day
                                    blind trial
                                </h2>
                                <ol>
                                    <li>
                                        <strong>
                                            Keep explicit offsets or UTC
                                            start/end columns:
                                        </strong>{" "}
                                        Avoid bare wall-clock strings like{" "}
                                        <code>2026-10-25 02:00</code> that lose
                                        the repeated fall-back hour.
                                    </li>
                                    <li>
                                        <strong>
                                            Check at least one clear summer day
                                            and one clear winter day:
                                        </strong>{" "}
                                        Verify zero unexpected dark-hour spills
                                        AND check solar-noon symmetry to rule
                                        out shaded midday-only blind spots.
                                    </li>
                                    <li>
                                        <strong>
                                            Verify units and metering point:
                                        </strong>{" "}
                                        Confirm whether the file carries AC
                                        revenue net export or inverter gross
                                        output, and whether quarter-hour rows
                                        report average MW or interval MWh (which
                                        differ by a factor of 4).
                                    </li>
                                    <li>
                                        <strong>
                                            Separate outages and curtailment
                                            before scoring:
                                        </strong>{" "}
                                        Read{" "}
                                        <a href={methodologyPath}>
                                            how we measure forecast accuracy
                                            without hindsight
                                        </a>{" "}
                                        for our cutoff and outage-separation
                                        rules,{" "}
                                        <a href={eu15Path}>
                                            15-minute solar imbalance and
                                            negative prices in Europe
                                        </a>{" "}
                                        for quarter-hour SDAC ramp exposure, or
                                        inspect our Turkish market spreadsheet
                                        template in the{" "}
                                        <a
                                            href={forecastFilePath}
                                            hrefLang="tr"
                                        >
                                            hourly MWh forecast file tester
                                            (Turkish)
                                        </a>
                                        .
                                    </li>
                                </ol>

                                <h3>Primary sources &amp; further reading</h3>
                                <ol className={styles.sources}>
                                    {timestampAlignmentSources.map(
                                        ({ title, url }) => (
                                            <li key={url}>
                                                <a
                                                    href={url}
                                                    rel="noopener noreferrer"
                                                >
                                                    {title}
                                                </a>
                                            </li>
                                        ),
                                    )}
                                </ol>
                            </section>
                        </article>
                    </div>

                    <section
                        className={styles.ctaBand}
                        aria-labelledby="sunrise-cta-heading"
                    >
                        <h2 id="sunrise-cta-heading">
                            Verify your meter history in a free Pyracast trial
                        </h2>
                        <p>
                            Inside a Pyracast workspace, uploaded solar meter
                            files run DST-safe interval validation,
                            sunrise/sunset edge checks, and—when a solar-only
                            file has at least three evaluable days—multi-day
                            clock-shift detection (files without solar output or
                            with fewer than three evaluable days record the sun
                            check as skipped).
                        </p>
                        <div className={styles.ctaLinks}>
                            <a
                                className={styles.ctaPrimary}
                                href={signUpPath("en")}
                            >
                                Start free trial
                            </a>
                            <a
                                className={styles.ctaSecondary}
                                href={methodologyPath}
                            >
                                How we measure forecasts
                            </a>
                        </div>
                    </section>
                </main>
            </SiteShell>
        </>
    );
}
