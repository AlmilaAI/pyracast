import { eu15Path } from "@/lib/eu15-metadata";
import {
    kgupAccuracyOpen,
    kgupAccuracyPath,
} from "@/lib/kgup-accuracy-metadata";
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
    {
        id: "cutoff-discipline",
        title: "Cutoffs, morning scores and Comparison",
    },
    { id: "outage-separation", title: "Separating outages & curtailment" },
    {
        id: "live-vs-replay",
        title: "Live issues vs. days calculated afterwards",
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
                                How we measure solar forecast <em>accuracy.</em>
                            </h1>
                            <div className={styles.date}>
                                <span>
                                    Updated{" "}
                                    <time dateTime={methodologyUpdated}>
                                        30 December 2026
                                    </time>
                                </span>
                                <span>
                                    Fixed morning cutoffs · Daylight-only
                                    scoring · Outage separation
                                </span>
                            </div>
                            <p>
                                Published and sales accuracy figures score one
                                forecast fixed at the declared morning cutoff
                                for each delivery day, before actual output is
                                known. We score only daylight hours, separate
                                recorded outages and curtailed meter hours from
                                weather error, and label every day calculated
                                afterwards.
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
                                    Two shortcuts make weak solar forecasts look
                                    near-flawless on slides while leaving desks
                                    exposed to imbalance bills:
                                </p>
                                <ul>
                                    <li>
                                        <strong>
                                            Night-hour padding and capacity
                                            denominators:
                                        </strong>{" "}
                                        Night hours produce 0.0 MW regardless of
                                        weather skill. Including ten dark hours
                                        in a 24-hour MAE shrinks headline error
                                        by 42% compared with the 14 lit hours.
                                        Dividing that diluted MAE by installed
                                        capacity turns a 28.9% miss on metered
                                        energy into “93.0% accuracy”.
                                    </li>
                                    <li>
                                        <strong>Post-gate data:</strong> Scoring
                                        weather runs published after gate close,
                                        mixing intraday nowcasts into day-ahead
                                        tables, or training on meter readings
                                        from the test period hides the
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
                                <h2>Cutoffs, morning scores and Comparison</h2>
                                <p>
                                    European Single Day-Ahead Coupling (SDAC)
                                    closes at <strong>D-1 12:00 CET</strong>.
                                    Turkish day-ahead bids close at{" "}
                                    <strong>D-1 12:30</strong> and first
                                    production schedules (KGÜP) are due at{" "}
                                    <strong>D-1 15:30</strong>.
                                </p>
                                <ul>
                                    <li>
                                        <strong>
                                            Published and sales accuracy:
                                        </strong>{" "}
                                        We score one forecast per delivery day
                                        fixed at the declared morning cutoff
                                        (for example, the D-1 09:00 morning
                                        mail), before actual output is known.
                                        Days calculated afterwards do not count
                                        as live morning scores. To check a
                                        decision-time file against a later bid
                                        or plan gate, save the file issued
                                        before that gate.
                                    </li>
                                    <li>
                                        <strong>
                                            Automatic Comparison in the app:
                                        </strong>{" "}
                                        When multiple eligible live forecasts
                                        qualify (made before delivery-day first
                                        daylight, and strictly before D-1 15:30
                                        when paired with an official Turkish
                                        schedule), automatic Comparison can
                                        choose the one with the smallest
                                        absolute error against measured output
                                        on common scored intervals. That choice
                                        happens after production is known. For
                                        example, in our home-page 13:00 demo,
                                        6.9 MWh forecast against 2.1 MWh output
                                        misses by 4.8 MWh; the screen ranks
                                        candidates on the sum across scored
                                        intervals, while reports score the
                                        single forecast fixed at the morning
                                        cutoff.
                                    </li>
                                    <li>
                                        <strong>
                                            Weather timing and meter lag:
                                        </strong>{" "}
                                        Weather runs enter a forecast only after
                                        their publication delay. Model fits use
                                        meter history through the two-day lag
                                        (D−2), so no fit predicts a day whose
                                        output it already saw.
                                    </li>
                                    <li>
                                        <strong>Daylight-only scoring:</strong>{" "}
                                        Night output is zero and never enters
                                        scored accuracy. Comparison divides the
                                        sum of absolute errors by measured
                                        production over the same daylight
                                        intervals. Pyracast and first KGÜP use
                                        only hours scored for both when
                                        compared. The percentage is omitted when
                                        production is zero or too low for a
                                        meaningful ratio.
                                    </li>
                                </ul>
                            </section>

                            <section id="outage-separation">
                                <h2>
                                    Separating outages and curtailment from
                                    weather error
                                </h2>
                                <p>
                                    An inverter trip, maintenance, or
                                    curtailment is not a weather miss. Keeping
                                    these separate prevents distorted reviews
                                    and biased calibration.
                                </p>
                                <ul>
                                    <li>
                                        <strong>
                                            Curtailed meter readings:
                                        </strong>{" "}
                                        Curtailed hours are removed from weather
                                        scoring and model training.
                                    </li>
                                    <li>
                                        <strong>
                                            Temporary grid export limits:
                                        </strong>{" "}
                                        On net-export plants, hours under a
                                        recorded grid limit are excluded from
                                        training while keeping capped targets
                                        auditable in comparison.
                                    </li>
                                    <li>
                                        <strong>
                                            Full and partial outages:
                                        </strong>{" "}
                                        Recorded full stops set expected output
                                        to zero; partial outages scale expected
                                        power to remaining in-service capacity.
                                    </li>
                                    <li>
                                        <strong>
                                            Proven stops vs. false zeros:
                                        </strong>{" "}
                                        Unrecorded proven stops leave training
                                        once generation resumes. Confirmed false
                                        meter zeros on a running plant leave
                                        training and scoring immediately as
                                        missing data.
                                    </li>
                                </ul>
                            </section>

                            <section id="live-vs-replay">
                                <h2>
                                    Live issues vs. days calculated afterwards
                                </h2>
                                <p>
                                    On a live plant, a qualifying morning
                                    forecast under the active model version
                                    (non-reserve) holds the day instead of being
                                    replaced by a replay. Earlier model versions
                                    or reserve runs can be updated, and later
                                    outage, capacity, or meter edits can append
                                    revisions or change displayed values—always
                                    from the originally recorded weather, never
                                    fresher weather.
                                </p>
                                <p>
                                    When no live morning forecast existed for a
                                    past day—such as uploaded meter history
                                    before going live—Pyracast computes a{" "}
                                    <strong>day calculated afterwards</strong>{" "}
                                    on the current meter point. Its archived
                                    weather is bounded by the original D-1
                                    forecast slot, while plant records reflect
                                    what is stored at calculation time, so
                                    corrected plant records can change displayed
                                    values. The screen selects deterministically
                                    (current morning slot, else newest
                                    calculation—never closest to output) and
                                    labels every such day as calculated
                                    afterwards, never presented as a live
                                    “as-issued” forecast.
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

                                {kgupAccuracyOpen() && (
                                    <p>
                                        <a href={kgupAccuracyPath("en")}>
                                            Model forecast and first KGÜP at
                                            licensed solar plants in Türkiye
                                        </a>
                                    </p>
                                )}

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
                            inspect forecasts calculated afterwards beside your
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
