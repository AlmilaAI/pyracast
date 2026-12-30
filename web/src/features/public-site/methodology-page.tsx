import { eu15Path } from "@/lib/eu15-metadata";
import {
    methodologyPath,
    methodologySources,
    methodologyStructuredGraph,
    methodologyUpdated,
} from "@/lib/methodology-metadata";
import { publicPath } from "@/lib/public-metadata";
import { signUpPath } from "@/lib/sign-up-path";
import { timestampAlignmentPath } from "@/lib/timestamp-alignment-metadata";
import { MethodologyStage } from "./instruments/methodology/stage";
import styles from "./instruments/methodology/page.module.css";
import { GuideReadingProgress } from "./guide-reading-progress";
import { SiteShell } from "./site-shell";
import { StructuredData } from "./structured-data";

const tocItems = [
    { id: "forecast-freeze", title: "Forecast-freeze scrubber" },
    { id: "why-accuracy-inflates", title: "Why “95% accuracy” claims mislead" },
    { id: "cutoff-discipline", title: "Cutoff discipline & zero leakage" },
    { id: "outage-separation", title: "Separating outages & curtailment" },
    {
        id: "live-vs-replay",
        title: "Live issues vs. historical replays",
    },
];

export function MethodologyPage() {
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
            <StructuredData data={methodologyStructuredGraph()} />
            <SiteShell
                language="en"
                page="guide"
                currentPath={methodologyPath}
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
                                How we measure solar forecast accuracy{" "}
                                <em>without hindsight.</em>
                            </h1>
                            <div className={styles.date}>
                                <span>
                                    Updated{" "}
                                    <time dateTime={methodologyUpdated}>
                                        29 December 2026
                                    </time>
                                </span>
                                <span>
                                    Day-ahead cutoffs · Daylight-only scoring ·
                                    Outage separation
                                </span>
                            </div>
                            <p>
                                A day-ahead solar forecast is only as honest as
                                the clock that froze it. Headline{" "}
                                <strong>“95% accuracy”</strong> claims can blend
                                zero-output night hours into the denominator or
                                score weather runs published after the market
                                gate closed. Pyracast tracks fixed decision-time
                                cutoffs, scores only daylight hours, separates
                                recorded outages and curtailed meter hours from
                                weather error, and labels every historical
                                replay as calculated afterwards—never “as
                                issued”.
                            </p>
                        </header>
                    </div>

                    <MethodologyStage />

                    <figure className={styles.coverFigure}>
                        <div className={styles.coverFrame}>
                            <picture>
                                <source
                                    type="image/avif"
                                    srcSet="/solar/methodology-cover-480.avif 480w, /solar/methodology-cover-960.avif 960w, /solar/methodology-cover-1344.avif 1344w"
                                    sizes="(max-width: 740px) 92vw, 1144px"
                                />
                                <source
                                    type="image/webp"
                                    srcSet="/solar/methodology-cover-480.webp 480w, /solar/methodology-cover-960.webp 960w, /solar/methodology-cover-1344.webp 1344w"
                                    sizes="(max-width: 740px) 92vw, 1144px"
                                />
                                <img
                                    src="/solar/methodology-cover-960.jpg"
                                    width={1344}
                                    height={756}
                                    loading="lazy"
                                    decoding="async"
                                    alt="Utility-scale solar rows split between bright sunlight and a passing cloud shadow illustrating forecast verification"
                                />
                            </picture>
                        </div>
                        <figcaption>
                            Forecast verification matters most on boundary days
                            where fog or fast cloud fronts break across a plant
                            after the day-ahead gate has closed.
                        </figcaption>
                    </figure>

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
                            <section id="why-accuracy-inflates">
                                <h2>Why “95% accuracy” claims mislead</h2>
                                <p>
                                    Two accounting shortcuts make mediocre solar
                                    forecasts look nearly flawless on a slide
                                    deck while leaving trading desks exposed to
                                    real imbalance bills:
                                </p>
                                <ul>
                                    <li>
                                        <strong>
                                            Night-hour padding and capacity
                                            denominators:
                                        </strong>{" "}
                                        Night hours produce 0.0 MW regardless of
                                        weather-forecast skill. Including ten
                                        dark hours in a 24-hour Mean Absolute
                                        Error shrinks headline error by 42%
                                        compared with the 14 lit hours alone.
                                        Dividing that diluted MAE by installed
                                        capacity can turn a 28.9% miss on
                                        metered energy into “93.0% accuracy”.
                                    </li>
                                    <li>
                                        <strong>
                                            Hindsight and post-gate leakage:
                                        </strong>{" "}
                                        Evaluating a weather run published after
                                        day-ahead gate closure, mixing intraday
                                        nowcasts into day-ahead tables, or
                                        training a model on meter readings that
                                        overlap the test period erases the exact
                                        uncertainty you had to trade through on
                                        D-1.
                                    </li>
                                </ul>

                                <h3>
                                    Illustrative 10.0 MW plant comparison
                                    (synthetic days)
                                </h3>
                                <table
                                    className={styles.workedTable}
                                    data-testid="worked-table"
                                >
                                    <thead>
                                        <tr>
                                            <th>Synthetic scenario</th>
                                            <th>Daylight weather error</th>
                                            <th>Daylight MAE</th>
                                            <th>24h padded “accuracy”</th>
                                        </tr>
                                    </thead>
                                    <tbody>
                                        <tr>
                                            <td>Sudden-fog day (14 lit h)</td>
                                            <td data-label="Daylight weather error">
                                                16.7 MWh (28.9%)
                                            </td>
                                            <td data-label="Daylight MAE">
                                                1.19 MW
                                            </td>
                                            <td data-label="24h padded “accuracy”">
                                                93.0% (0.70 MW)
                                            </td>
                                        </tr>
                                        <tr>
                                            <td>Clear day (14 lit h)</td>
                                            <td data-label="Daylight weather error">
                                                1.2 MWh (1.5%)
                                            </td>
                                            <td data-label="Daylight MAE">
                                                0.09 MW
                                            </td>
                                            <td data-label="24h padded “accuracy”">
                                                99.5% (0.05 MW)
                                            </td>
                                        </tr>
                                        <tr>
                                            <td>
                                                Outage / curtailed day (11
                                                scored h; 3 h 11:00–14:00
                                                curtailed, 16.6 MWh excluded)
                                            </td>
                                            <td data-label="Daylight weather error">
                                                1.6 MWh (3.2%)
                                            </td>
                                            <td data-label="Daylight MAE">
                                                0.15 MW
                                            </td>
                                            <td data-label="24h padded “accuracy”">
                                                99.3% (0.07 MW)
                                            </td>
                                        </tr>
                                    </tbody>
                                </table>
                            </section>

                            <section id="cutoff-discipline">
                                <h2>Cutoff discipline &amp; zero leakage</h2>
                                <p>
                                    European Single Day-Ahead Coupling (SDAC)
                                    closes at <strong>D-1 12:00 CET</strong>,
                                    while Turkish day-ahead bids close at{" "}
                                    <strong>D-1 12:30</strong> and production
                                    schedules (KGÜP) are due at{" "}
                                    <strong>D-1 15:30</strong>. A forecast is
                                    only decision-grade if every input was
                                    already published before the gate closed.
                                </p>
                                <ul>
                                    <li>
                                        <strong>
                                            Publication-gated weather runs:
                                        </strong>{" "}
                                        Numerical weather runs enter a forecast
                                        only after their publication lag (five
                                        to eight hours after cycle start), so a
                                        day-ahead bid before 12:00 CET uses
                                        already-published 18Z (D-2) and 00Z
                                        (D-1) cycles—never a 12Z run that does
                                        not exist yet—and pins one consistent
                                        snapshot across the horizon.
                                    </li>
                                    <li>
                                        <strong>
                                            Strict meter lag and non-leaking
                                            fits:
                                        </strong>{" "}
                                        Forecasting delivery day D uses only
                                        meter history up to the two-day meter
                                        lag (through D−2), and model fits are
                                        stored by the first day they answer for
                                        so no fit ever predicts a day whose
                                        production it already saw.
                                    </li>
                                    <li>
                                        <strong>
                                            Decision-time vs. comparison views:
                                        </strong>{" "}
                                        Decision-time accuracy evaluates the
                                        exact forecast standing at each fixed
                                        cutoff (morning mail, day-ahead bid
                                        close, and plan filing). In automatic
                                        live historical comparison, Pyracast
                                        checks eligible morning forecasts made
                                        before first daylight (and strictly
                                        before D-1 15:30 whenever paired against
                                        an official production plan); when
                                        multiple pre-daylight morning runs
                                        qualify, automatic comparison picks the
                                        lowest-error morning candidate, whereas
                                        fixed-cutoff reports hold the single
                                        deadline issue.
                                    </li>
                                    <li>
                                        <strong>Daylight-only scoring:</strong>{" "}
                                        Comparison divides the sum of absolute
                                        errors by measured production over the
                                        same daylight intervals. Pyracast and
                                        first KGÜP use only hours scored for
                                        both when compared. The percentage is
                                        omitted when production is zero or too
                                        low for a meaningful ratio.
                                    </li>
                                </ul>
                            </section>

                            <section id="outage-separation">
                                <h2>
                                    Separating outages and curtailment from
                                    weather error
                                </h2>
                                <p>
                                    An inverter trip, transformer maintenance,
                                    or curtailment event is not a weather
                                    forecast miss. Leaving non-weather events
                                    unseparated distorts performance reviews and
                                    biases future clear-day calibration.
                                </p>
                                <ul>
                                    <li>
                                        <strong>
                                            Curtailed meter readings:
                                        </strong>{" "}
                                        When a meter hour is marked curtailed,
                                        Pyracast removes that entire hour from
                                        weather accuracy scoring so its error
                                        cell stays blank rather than inflating
                                        weather error.
                                    </li>
                                    <li>
                                        <strong>
                                            Temporary grid export limits:
                                        </strong>{" "}
                                        On net-export plants, hours overlapping
                                        a recorded grid limit are excluded from
                                        model training even with positive
                                        generation. In operational comparison,
                                        technical limits and operator orders
                                        adjust expected power and retain their
                                        MWh differences so dispatch teams can
                                        audit compliance against the capped
                                        target.
                                    </li>
                                    <li>
                                        <strong>
                                            Full and partial plant outages:
                                        </strong>{" "}
                                        Recorded full stops score against zero
                                        expected output; partial equipment
                                        outages scale the whole-plant weather
                                        forecast down to remaining in-service
                                        panels and inverter capacity so only
                                        covered energy is removed.
                                    </li>
                                    <li>
                                        <strong>
                                            Proven stops vs. confirmed false
                                            zeros:
                                        </strong>{" "}
                                        After production resumes, unrecorded
                                        proven stops are excluded from model
                                        training so they do not pull down
                                        learned plant levels. Confirmed false
                                        meter zeros on a running plant are
                                        excluded immediately—without waiting for
                                        production to resume—and appear as
                                        missing in comparison rather than zero
                                        generation.
                                    </li>
                                </ul>
                            </section>

                            <section id="live-vs-replay">
                                <h2>
                                    Live issues vs. retrospective historical
                                    evaluations
                                </h2>
                                <p>
                                    When a plant is running live on Pyracast, a
                                    day holds the live forecast issued the
                                    morning before delivery under the active
                                    model version (without a reserve flag), and
                                    nothing replaces that holding issue. Earlier
                                    model versions or reserved live runs can be
                                    updated to the active version, and later
                                    outage or capacity edits recompute affected
                                    hours from the originally recorded weather
                                    snapshot without pulling fresher weather.
                                </p>
                                <p>
                                    When a new team uploads historical metered
                                    production to evaluate Pyracast before going
                                    live, no live issue existed on those past
                                    mornings. Pyracast computes retrospective
                                    past-day estimates on the plant’s current
                                    meter point using{" "}
                                    <strong>
                                        the archived weather runs published by
                                        the previous day’s cutoff and the plant
                                        records stored by the request time
                                    </strong>
                                    —never future weather, and never selecting
                                    whichever estimate came closest to actual
                                    generation (selecting deterministically by
                                    the current morning slot or newest
                                    calculation). Every replayed day is
                                    explicitly labelled as calculated afterwards
                                    and is never presented as a live “as-issued”
                                    forecast.
                                </p>
                                <p>
                                    For European portfolios settling on
                                    quarter-hour schedules, see also our guide
                                    to{" "}
                                    <a href={eu15Path}>
                                        15-minute solar imbalance and negative
                                        prices in Europe
                                    </a>
                                    . Before uploading meter history for a
                                    benchmark, check for interval-end and DST
                                    shifts with{" "}
                                    <a href={timestampAlignmentPath}>
                                        The Sunrise Test
                                    </a>
                                    .
                                </p>

                                <h3>Primary sources</h3>
                                <ol className={styles.sources}>
                                    {methodologySources.map(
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
                        aria-labelledby="methodology-cta-heading"
                    >
                        <h2 id="methodology-cta-heading">
                            Audit Pyracast on your own metered history
                        </h2>
                        <p>
                            Start a free trial and upload past generation to
                            inspect cutoff-disciplined forecasts beside your
                            actual output—including fog days, clouds, and
                            curtailed hours.
                        </p>
                        <div className={styles.ctaLinks}>
                            <a
                                className={styles.ctaPrimary}
                                href={signUpPath("en")}
                            >
                                Start free trial
                            </a>
                            <a className={styles.ctaSecondary} href={eu15Path}>
                                Explore EU 15-min imbalance
                            </a>
                        </div>
                    </section>
                </main>
            </SiteShell>
        </>
    );
}
