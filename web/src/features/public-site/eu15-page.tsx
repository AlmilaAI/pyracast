import type { CSSProperties } from "react";
import {
    eu15Path,
    eu15Sources,
    eu15StructuredGraph,
    eu15Updated,
} from "@/lib/eu15-metadata";
import { methodologyPath } from "@/lib/methodology-metadata";
import { publicPath } from "@/lib/public-metadata";
import { signUpPath } from "@/lib/sign-up-path";
import { eu15Colours } from "@/styles/tokens";
import { Eu15Stage } from "./instruments/eu15/stage";
import styles from "./instruments/eu15/page.module.css";
import { GuideReadingProgress } from "./guide-reading-progress";
import { SiteShell } from "./site-shell";
import { StructuredData } from "./structured-data";

const tocItems = [
    { id: "four-quarters", title: "1 hour hides 4 quarters" },
    {
        id: "negative-price-breakeven",
        title: "Negative-price curtailment breakeven",
    },
    { id: "rules-and-sources", title: "European 15-min & EEG rules" },
    { id: "pyracast-15min", title: "15-minute forecasts in Pyracast" },
];

export function Eu15Page() {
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
            <StructuredData data={eu15StructuredGraph()} />
            <SiteShell
                language="en"
                page="guide"
                currentPath={eu15Path}
                languageHref={`${publicPath("tr", "home")}?language=tr`}
                adaptiveSurface={false}
            >
                <main
                    id="main-content"
                    tabIndex={-1}
                    className={styles.page}
                    data-instrument-page=""
                    style={eu15Colours as CSSProperties}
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
                                15-minute solar imbalance and{" "}
                                <em>negative prices in Europe.</em>
                            </h1>
                            <div className={styles.date}>
                                <span>
                                    Updated{" "}
                                    <time dateTime={eu15Updated}>
                                        29 December 2026
                                    </time>
                                </span>
                                <span>
                                    SDAC 15-min MTU · −€600/MWh floor · EEG §§
                                    51/51a/100
                                </span>
                            </div>
                            <p>
                                Since delivery day{" "}
                                <strong>1 October 2025</strong> (trading day 30
                                September 2025), Europe’s Single Day-Ahead
                                Coupling (SDAC) clears in 15-minute intervals. A
                                flat hourly schedule that hits an exact{" "}
                                <strong>6.0 MWh</strong> hourly total can still
                                leave <strong>3.0 MWh</strong> of quarter-hour
                                absolute deviations (before portfolio netting
                                inside a balancing group)—and when spot prices
                                turn negative, curtailment pays off only when
                                your contract, support rules, and intraday
                                buyback position align.
                            </p>
                        </header>
                    </div>

                    <Eu15Stage />

                    <figure className={styles.coverFigure}>
                        <div className={styles.coverFrame}>
                            <picture>
                                <source
                                    type="image/avif"
                                    srcSet="/solar/eu-15min-cover-480.avif 480w, /solar/eu-15min-cover-960.avif 960w, /solar/eu-15min-cover-1344.avif 1344w"
                                    sizes="(max-width: 740px) 92vw, 1144px"
                                />
                                <source
                                    type="image/webp"
                                    srcSet="/solar/eu-15min-cover-480.webp 480w, /solar/eu-15min-cover-960.webp 960w, /solar/eu-15min-cover-1344.webp 1344w"
                                    sizes="(max-width: 740px) 92vw, 1144px"
                                />
                                <img
                                    src="/solar/eu-15min-cover-960.jpg"
                                    width={1344}
                                    height={756}
                                    loading="lazy"
                                    decoding="async"
                                    alt="Utility-scale European solar rows under low-angle sunlight illustrating quarter-hour generation ramps"
                                />
                            </picture>
                        </div>
                        <figcaption>
                            Quarter-hour ramps compound imbalance during morning
                            sun-up, afternoon drop-off, and passing cloud
                            breaks.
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
                            <section id="rules-and-sources">
                                <h2>
                                    European 15-minute market &amp; German EEG
                                    rules
                                </h2>
                                <p>
                                    Two structural shifts now govern day-ahead
                                    solar dispatch across European bidding
                                    zones:
                                </p>
                                <ul>
                                    <li>
                                        <strong>
                                            15-minute SDAC Market Time Unit
                                            (MTU):
                                        </strong>{" "}
                                        Went live on trading day 30 September
                                        2025 for delivery day 1 October 2025,
                                        aligning day-ahead clearing with
                                        15-minute intraday and imbalance
                                        settlement.
                                    </li>
                                    <li>
                                        <strong>
                                            −€600/MWh SDAC clearing price floor:
                                        </strong>{" "}
                                        Under the Harmonised Maximum and Minimum
                                        Clearing Prices (HMMCP) methodology,
                                        automatic adjustment triggers when
                                        clearing prices drop below 70% of the
                                        active floor across two MTUs on two days
                                        within 30 rolling days. Following
                                        triggers on 25 April and 30 April 2026,
                                        the All NEMO Committee lowered the SDAC
                                        minimum clearing price from −€500/MWh to{" "}
                                        <strong>−€600/MWh</strong> effective
                                        trading day 28 May 2026 (delivery day 29
                                        May 2026).
                                    </li>
                                    <li>
                                        <strong>
                                            German EEG 2023 §§ 51, 51a, 100
                                            &amp; Anlage 1 (effective 25
                                            February 2025):
                                        </strong>{" "}
                                        Under Anlage 1, the EEG market premium
                                        is the positive difference between the
                                        reference value (
                                        <em>anzulegender Wert</em>) and the
                                        monthly or annual solar market value (by
                                        commissioning cohort). Under § 51 Abs.
                                        1, the reference value drops to €0 for
                                        every period with a negative day-ahead
                                        spot price—applying from the first
                                        negative quarter-hour for plants under
                                        the post-25 February 2025 rules. § 51
                                        Abs. 2 exempts installations below 100
                                        kW until the end of the calendar year in
                                        which a smart metering system is
                                        installed, and installations below 2 kW
                                        until the end of the calendar year in
                                        which BNetzA issues the determination
                                        under § 85 Abs. 2 Nr. 12. Under § 51a
                                        Abs. 2, zero-remunerated solar
                                        quarter-hours are multiplied by 0.5 and
                                        rounded up into full-load quarter-hour
                                        quotas allocated across seasonal months,
                                        ending at the close of the month in
                                        which the final quota is consumed. Under
                                        § 100 Abs. 46–47, transitional
                                        applicability depends on both tender
                                        period and commissioning date (with
                                        voluntary opt-in for eligible existing
                                        installations).
                                    </li>
                                </ul>

                                <aside
                                    className={`${styles.methodBox} ${styles.transitionNote}`}
                                    aria-labelledby="eeg-2027-note"
                                    data-testid="eeg-2027-note"
                                >
                                    <strong id="eeg-2027-note">
                                        2027 German EEG transition note (as of
                                        29 December 2026)
                                    </strong>
                                    <p>
                                        Germany promulgated the EEG 2027 reform
                                        on <strong>23 December 2026</strong> (
                                        <a
                                            href="https://www.recht.bund.de/bgbl/1/2026/426/VO.html"
                                            rel="noopener noreferrer"
                                        >
                                            BGBl. 2026 I Nr. 426
                                        </a>
                                        ; committee report{" "}
                                        <a
                                            href="https://dserver.bundestag.de/btd/21/096/2109691.pdf"
                                            rel="noopener noreferrer"
                                        >
                                            BT-Drs. 21/9691
                                        </a>
                                        ), scheduled to take effect on 1 January
                                        2027. Under <strong>§ 104</strong>,
                                        newly created or amended EEG 2027
                                        support entitlements remain subject to
                                        European Commission state-aid approval
                                        before payout; existing installations
                                        and eligible transitional cohorts (which
                                        can depend on tender as well as
                                        commissioning dates) remain governed by
                                        § 100. The interactive calculator above
                                        models the active EEG 2023 § 51
                                        zero-floor cutoff and Anlage 1 market
                                        premium (not post-year-20 § 51a support
                                        extensions).
                                    </p>
                                </aside>

                                <h3>Worked comparison for a 6.0 MWh hour</h3>
                                <table
                                    className={styles.workedTable}
                                    data-testid="worked-table"
                                >
                                    <thead>
                                        <tr>
                                            <th>Contract regime</th>
                                            <th>At −€45/MWh (inject)</th>
                                            <th>At −€45/MWh (curtail)</th>
                                            <th>At +€20/MWh (inject)</th>
                                        </tr>
                                    </thead>
                                    <tbody>
                                        <tr>
                                            <td>Merchant / spot</td>
                                            <td data-label="At −€45/MWh (inject)">
                                                −€270.00
                                            </td>
                                            <td data-label="At −€45/MWh (curtail)">
                                                €0.00 (pre-gate)
                                            </td>
                                            <td data-label="At +€20/MWh (inject)">
                                                +€120.00
                                            </td>
                                        </tr>
                                        <tr>
                                            <td>
                                                EEG / 0-floor (€70 award, €50
                                                market value)
                                            </td>
                                            <td data-label="At −€45/MWh (inject)">
                                                −€270.00
                                            </td>
                                            <td data-label="At −€45/MWh (curtail)">
                                                €0.00 (pre-gate)
                                            </td>
                                            <td data-label="At +€20/MWh (inject)">
                                                +€240.00
                                            </td>
                                        </tr>
                                        <tr>
                                            <td>
                                                Fixed PPA — sold D-1 (€65/MWh)
                                            </td>
                                            <td data-label="At −€45/MWh (inject)">
                                                +€390.00
                                            </td>
                                            <td data-label="At −€45/MWh (curtail)">
                                                +€660.00 (full buyback)
                                            </td>
                                            <td data-label="At +€20/MWh (inject)">
                                                +€390.00
                                            </td>
                                        </tr>
                                    </tbody>
                                </table>

                                <h3>Primary sources</h3>
                                <ol className={styles.sources}>
                                    {eu15Sources.map(({ title, url }) => (
                                        <li key={url}>
                                            <a
                                                href={url}
                                                rel="noopener noreferrer"
                                            >
                                                {title}
                                            </a>
                                        </li>
                                    ))}
                                </ol>
                            </section>

                            <section id="pyracast-15min">
                                <h2>15-minute forecasts in Pyracast</h2>
                                <p>
                                    Pyracast delivers tomorrow’s solar
                                    generation forecast in hourly or 15-minute
                                    intervals, compares past forecasts with
                                    metered production, and accounts for
                                    recorded plant outages.
                                </p>
                                <p>
                                    For 15-minute delivery, Pyracast
                                    disaggregates each issued hour into four
                                    quarters using clear-sky solar geometry so
                                    morning and evening ramps reflect actual sun
                                    elevation while summing exactly to the
                                    hourly forecast. Broken-sky intra-hour cloud
                                    transients cannot be resolved from hourly
                                    weather fields and remain residual balancing
                                    risk. See{" "}
                                    <a href={methodologyPath}>
                                        how we measure forecast accuracy without
                                        hindsight
                                    </a>{" "}
                                    for our cutoff and outage-separation rules.
                                </p>
                            </section>
                        </article>
                    </div>

                    <section
                        className={styles.ctaBand}
                        aria-labelledby="eu15-cta-heading"
                    >
                        <h2 id="eu15-cta-heading">
                            Evaluate Pyracast against your plant’s metered
                            history
                        </h2>
                        <p>
                            Run a free trial with no commitment. Upload past
                            production to inspect day-ahead forecasts alongside
                            actual output, including the days that were hard to
                            call.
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
                                href={publicPath("en", "home")}
                            >
                                See how Pyracast works
                            </a>
                        </div>
                    </section>
                </main>
            </SiteShell>
        </>
    );
}
