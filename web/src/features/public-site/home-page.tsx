import { headers } from "next/headers";
import { trialPaths } from "@/lib/trial-metadata";
import { clippingLabPath } from "@/lib/clipping-lab-metadata";
import { tryRequestBundle } from "@/lib/content/request";
import { kupstPath } from "@/lib/content/paths";
import { eu15Path } from "@/lib/eu15-metadata";
import { kgupAccuracyFile } from "@/lib/kgup-accuracy-file";
import { kgupAccuracyPath } from "@/lib/kgup-accuracy-metadata";
import { forecastFilePath } from "@/lib/forecast-file-metadata";
import { methodologyPath } from "@/lib/methodology-metadata";
import { proofRequestPath } from "@/lib/proof-request-metadata";
import { marketPages, publicPath } from "@/lib/public-metadata";
import { ContactEmail } from "@/ui/contact-email";
import { homeCopy, type PublicLanguage } from "./home-copy";
import { plantFinderCopy } from "./plant-finder-copy";
import { operatorDetails } from "./legal-copy";
import { SiteShell } from "./site-shell";
import { ComparisonExample } from "./comparison-example";
import { accuracyFrom, dayRange } from "./kgup-accuracy";
import { kgupAccuracyCopy } from "./kgup-accuracy-copy";
import { HomeStory } from "./home-story/home-story";
import { MarketDay } from "./market-day";
import { Opening } from "./opening";
import countries from "./countries.json";
import provinces from "./provinces.json";
import { konya } from "./places";
import type { Place } from "./solar";
import { normalizeTurkishSearch } from "./turkish-search";
import stripStyles from "./home-decision-strip.module.css";
import styles from "./home.module.css";

const EARTH_RADIUS_KM = 6371;

const WIDE_COUNTRIES = new Set([
    "AR",
    "AU",
    "BR",
    "CA",
    "CL",
    "CN",
    "DK",
    "ES",
    "FR",
    "GB",
    "GL",
    "ID",
    "IN",
    "KZ",
    "KI",
    "MX",
    "NL",
    "NO",
    "NZ",
    "PF",
    "PT",
    "RU",
    "US",
    "ZA",
]);

const MULTI_COUNTRY_ZONES: Readonly<Record<string, readonly string[]>> = {
    AR: [
        "America/Argentina/Buenos_Aires",
        "America/Argentina/Catamarca",
        "America/Argentina/Cordoba",
        "America/Argentina/Jujuy",
        "America/Argentina/La_Rioja",
        "America/Argentina/Mendoza",
        "America/Argentina/Rio_Gallegos",
        "America/Argentina/Salta",
        "America/Argentina/San_Juan",
        "America/Argentina/San_Luis",
        "America/Argentina/Tucuman",
        "America/Argentina/Ushuaia",
        "America/Buenos_Aires",
        "America/Cordoba",
        "America/Mendoza",
    ],
    AU: [
        "Australia/Sydney",
        "Australia/Melbourne",
        "Australia/Brisbane",
        "Australia/Perth",
        "Australia/Adelaide",
        "Australia/Hobart",
        "Australia/Darwin",
        "Australia/Broken_Hill",
        "Australia/Eucla",
        "Australia/Lindeman",
        "Australia/Lord_Howe",
        "Antarctica/Macquarie",
        "Indian/Christmas",
        "Indian/Cocos",
        "Pacific/Norfolk",
    ],
    BR: [
        "America/Noronha",
        "America/Belem",
        "America/Fortaleza",
        "America/Recife",
        "America/Araguaina",
        "America/Maceio",
        "America/Bahia",
        "America/Sao_Paulo",
        "America/Campo_Grande",
        "America/Cuiaba",
        "America/Santarem",
        "America/Porto_Velho",
        "America/Boa_Vista",
        "America/Manaus",
        "America/Eirunepe",
        "America/Rio_Branco",
    ],
    CA: [
        "America/St_Johns",
        "America/Halifax",
        "America/Glace_Bay",
        "America/Moncton",
        "America/Goose_Bay",
        "America/Blanc-Sablon",
        "America/Toronto",
        "America/Iqaluit",
        "America/Atikokan",
        "America/Winnipeg",
        "America/Resolute",
        "America/Rankin_Inlet",
        "America/Regina",
        "America/Swift_Current",
        "America/Edmonton",
        "America/Cambridge_Bay",
        "America/Inuvik",
        "America/Creston",
        "America/Dawson_Creek",
        "America/Fort_Nelson",
        "America/Whitehorse",
        "America/Dawson",
        "America/Vancouver",
    ],
    CD: ["Africa/Kinshasa", "Africa/Lubumbashi"],
    CL: [
        "America/Santiago",
        "America/Punta_Arenas",
        "America/Coyhaique",
        "Pacific/Easter",
    ],
    CY: ["Asia/Nicosia", "Asia/Famagusta", "Europe/Nicosia"],
    DK: [
        "Europe/Copenhagen",
        "America/Nuuk",
        "America/Godthab",
        "Atlantic/Faroe",
    ],
    EC: ["America/Guayaquil", "Pacific/Galapagos"],
    ES: ["Europe/Madrid", "Atlantic/Canary", "Africa/Ceuta"],
    FM: ["Pacific/Chuuk", "Pacific/Pohnpei", "Pacific/Kosrae"],
    FR: [
        "Europe/Paris",
        "America/Guadeloupe",
        "America/Martinique",
        "America/Cayenne",
        "Indian/Reunion",
        "Indian/Mayotte",
        "Pacific/Tahiti",
        "Pacific/Noumea",
    ],
    GL: [
        "America/Nuuk",
        "America/Godthab",
        "America/Danmarkshavn",
        "America/Scoresbysund",
        "America/Thule",
    ],
    ID: ["Asia/Jakarta", "Asia/Pontianak", "Asia/Makassar", "Asia/Jayapura"],
    KI: ["Pacific/Tarawa", "Pacific/Kanton", "Pacific/Kiritimati"],
    KZ: [
        "Asia/Almaty",
        "Asia/Qyzylorda",
        "Asia/Qostanay",
        "Asia/Aqtobe",
        "Asia/Aqtau",
        "Asia/Atyrau",
        "Asia/Oral",
    ],
    MN: ["Asia/Ulaanbaatar", "Asia/Hovd", "Asia/Choibalsan"],
    MX: [
        "America/Mexico_City",
        "America/Cancun",
        "America/Merida",
        "America/Monterrey",
        "America/Matamoros",
        "America/Chihuahua",
        "America/Ciudad_Juarez",
        "America/Ojinaga",
        "America/Mazatlan",
        "America/Bahia_Banderas",
        "America/Hermosillo",
        "America/Tijuana",
    ],
    NL: ["Europe/Amsterdam", "America/Curacao", "America/Aruba"],
    NO: ["Europe/Oslo", "Arctic/Longyearbyen"],
    NZ: ["Pacific/Auckland", "Pacific/Chatham"],
    PF: ["Pacific/Tahiti", "Pacific/Marquesas", "Pacific/Gambier"],
    PG: ["Pacific/Port_Moresby", "Pacific/Bougainville"],
    PT: ["Europe/Lisbon", "Atlantic/Madeira", "Atlantic/Azores"],
    RU: [
        "Europe/Kaliningrad",
        "Europe/Moscow",
        "Europe/Simferopol",
        "Europe/Kirov",
        "Europe/Volgograd",
        "Europe/Astrakhan",
        "Europe/Saratov",
        "Europe/Ulyanovsk",
        "Europe/Samara",
        "Asia/Yekaterinburg",
        "Asia/Omsk",
        "Asia/Novosibirsk",
        "Asia/Barnaul",
        "Asia/Tomsk",
        "Asia/Novokuznetsk",
        "Asia/Krasnoyarsk",
        "Asia/Irkutsk",
        "Asia/Chita",
        "Asia/Yakutsk",
        "Asia/Khandyga",
        "Asia/Vladivostok",
        "Asia/Ust-Nera",
        "Asia/Magadan",
        "Asia/Sakhalin",
        "Asia/Srednekolymsk",
        "Asia/Kamchatka",
        "Asia/Anadyr",
    ],
    UA: [
        "Europe/Kyiv",
        "Europe/Kiev",
        "Europe/Simferopol",
        "Europe/Uzhgorod",
        "Europe/Zaporozhye",
    ],
    US: [
        "America/New_York",
        "America/Detroit",
        "America/Kentucky/Louisville",
        "America/Kentucky/Monticello",
        "America/Indiana/Indianapolis",
        "America/Indiana/Vincennes",
        "America/Indiana/Winamac",
        "America/Indiana/Marengo",
        "America/Indiana/Petersburg",
        "America/Indiana/Vevay",
        "America/Chicago",
        "America/Indiana/Tell_City",
        "America/Indiana/Knox",
        "America/Menominee",
        "America/North_Dakota/Center",
        "America/North_Dakota/New_Salem",
        "America/North_Dakota/Beulah",
        "America/Denver",
        "America/Boise",
        "America/Phoenix",
        "America/Los_Angeles",
        "America/Anchorage",
        "America/Juneau",
        "America/Sitka",
        "America/Metlakatla",
        "America/Yakutat",
        "America/Nome",
        "America/Adak",
        "Pacific/Honolulu",
    ],
};

const serverProvinces: readonly Place[] = Object.entries(provinces).map(
    ([name, coords]) => ({
        name,
        latitude: coords[0]!,
        longitude: coords[1]!,
        zone: "Europe/Istanbul",
    }),
);

const serverProvincesByKey = new Map<string, Place>(
    serverProvinces.map((item) => [normalizeTurkishSearch(item.name), item]),
);

function decodeGeoText(raw: string): string {
    let text = raw.trim();
    if (!text) return "";
    if (/%[0-9a-fA-F]{2}/.test(text)) {
        try {
            text = decodeURIComponent(text);
        } catch {
            // Keep original when malformed percent sequence appears.
        }
    }
    if (/[\u0080-\u00ff]/.test(text) && /Ã|Ä|Å|Ø|Þ/.test(text)) {
        try {
            const bytes = Uint8Array.from(
                text,
                (ch) => ch.charCodeAt(0) & 0xff,
            );
            const utf8 = new TextDecoder("utf-8", { fatal: true }).decode(
                bytes,
            );
            if (utf8) text = utf8;
        } catch {
            // Not double-encoded UTF-8 over Latin-1.
        }
    }
    return text;
}

function findServerProvince(raw: string | null | undefined): Place | null {
    if (!raw) return null;
    const cleaned = decodeGeoText(raw)
        .replace(/\b(province|ili|il)\b/giu, "")
        .trim();
    if (!cleaned) return null;
    return serverProvincesByKey.get(normalizeTurkishSearch(cleaned)) ?? null;
}

export function serverProvince(name: string): Place {
    return findServerProvince(name) ?? konya;
}

function countryPlace(country: string): Place | null {
    const code = country.trim().toUpperCase();
    if (!Object.hasOwn(countries, code)) return null;
    const [name, latitude, longitude, zone] = countries[
        code as keyof typeof countries
    ] as [string, number, number, string];
    return { name, latitude, longitude, zone };
}

function sanitizeCityName(raw: string | null | undefined): string | null {
    if (!raw) return null;
    const decoded = decodeGeoText(raw).replaceAll(/\s+/g, " ").trim();
    if (decoded.length < 2 || decoded.length > 40) return null;
    if (!/^[\p{L}][\p{L}\p{M}\s.'’-]*$/u.test(decoded)) return null;
    const lower = decoded.toLowerCase();
    if (lower === "unknown" || lower === "xx" || lower === "t1") return null;
    return decoded;
}

function parseCoordinate(
    raw: string | null | undefined,
    min: number,
    max: number,
): number | null {
    if (!raw) return null;
    const trimmed = raw.trim();
    if (!trimmed) return null;
    const value = Number(trimmed);
    if (!Number.isFinite(value) || value < min || value > max) return null;
    return value;
}

function isValidTimeZone(raw: string | null | undefined): raw is string {
    if (!raw) return false;
    const zone = raw.trim();
    if (
        zone.length < 3 ||
        zone.length > 64 ||
        !zone.includes("/") ||
        zone.startsWith("Etc/")
    ) {
        return false;
    }
    try {
        new Intl.DateTimeFormat("en-US", { timeZone: zone });
        return true;
    } catch {
        return false;
    }
}

function haversineKm(
    lat1: number,
    lon1: number,
    lat2: number,
    lon2: number,
): number {
    const rad = Math.PI / 180;
    const dLat = (lat2 - lat1) * rad;
    const dLon = (lon2 - lon1) * rad;
    const a =
        Math.sin(dLat / 2) ** 2 +
        Math.cos(lat1 * rad) * Math.cos(lat2 * rad) * Math.sin(dLon / 2) ** 2;
    return 2 * EARTH_RADIUS_KM * Math.asin(Math.min(1, Math.sqrt(a)));
}

function nearestProvince(latitude: number, longitude: number): Place | null {
    if (
        latitude < 35.5 ||
        latitude > 42.5 ||
        longitude < 25.5 ||
        longitude > 45.0
    ) {
        return null;
    }
    let best: Place | null = null;
    let bestDist = Infinity;
    for (const candidate of serverProvinces) {
        const d = haversineKm(
            latitude,
            longitude,
            candidate.latitude,
            candidate.longitude,
        );
        if (d < bestDist) {
            bestDist = d;
            best = candidate;
        }
    }
    return bestDist <= 140 ? best : null;
}

function resolveCountryZone(
    country: string,
    rawZone: string | null | undefined,
    defaultZone: string,
): string | null {
    const allowed = MULTI_COUNTRY_ZONES[country];
    if (!allowed) {
        if (!rawZone) return defaultZone;
        const zone = rawZone.trim();
        return zone === defaultZone ? defaultZone : null;
    }
    const zone = rawZone?.trim();
    if (!isValidTimeZone(zone)) return null;
    return allowed.includes(zone) ? zone : null;
}

export function resolveVisitorPlace(geo: {
    country?: string | null;
    city?: string | null;
    region?: string | null;
    latitude?: string | null;
    longitude?: string | null;
    timezone?: string | null;
}): Place {
    const country = (geo.country ?? "").trim().toUpperCase();
    const lat = parseCoordinate(geo.latitude, -90, 90);
    const lon = parseCoordinate(geo.longitude, -180, 180);

    if (country === "TR") {
        const direct =
            findServerProvince(geo.city) ?? findServerProvince(geo.region);
        if (direct) return direct;
        if (lat !== null && lon !== null) {
            const snapped = nearestProvince(lat, lon);
            if (snapped) return snapped;
        }
        return konya;
    }

    const fallback = countryPlace(country);
    if (!fallback) return konya;

    const cleanCity = sanitizeCityName(geo.city);
    if (!cleanCity) return fallback;
    if (
        normalizeTurkishSearch(cleanCity) ===
        normalizeTurkishSearch(fallback.name)
    ) {
        return fallback;
    }

    const zone = resolveCountryZone(country, geo.timezone, fallback.zone);
    if (
        lat === null ||
        lon === null ||
        (Math.abs(lat) < 0.05 && Math.abs(lon) < 0.05) ||
        zone === null
    ) {
        return fallback;
    }

    const maxKm = WIDE_COUNTRIES.has(country) ? 8500 : 1800;
    if (haversineKm(lat, lon, fallback.latitude, fallback.longitude) > maxKm) {
        return fallback;
    }

    return {
        name: cleanCity,
        latitude: Number(lat.toFixed(1)),
        longitude: Number(lon.toFixed(1)),
        zone,
    };
}

type DecisionTask = Readonly<{
    title: string;
    detail: string;
    href: string;
}>;

const enDecisionStrip: { heading: string; tasks: readonly DecisionTask[] } = {
    heading: "Explore before you sign up",
    tasks: [
        {
            title: "How we measure forecasts",
            detail: "See how day-ahead cutoffs freeze forecasts and keep outages separate.",
            href: methodologyPath,
        },
        {
            title: "Explore 15-minute solar ramps",
            detail: "Inspect quarter-hour SDAC imbalance and negative-price curtailment breakeven.",
            href: eu15Path,
        },
        {
            title: "Compare forecasts with actual generation",
            detail: "Scrub hour by hour through clear, cloudy, and outage examples above.",
            href: "#comparison",
        },
    ],
};

async function decisionTasks(language: PublicLanguage): Promise<{
    heading: string;
    tasks: readonly DecisionTask[];
}> {
    if (language === "en") return enDecisionStrip;
    const hasKupstGuide = Boolean(
        (await tryRequestBundle())?.articles.some(
            ({ meta }) => meta.path === kupstPath,
        ),
    );
    return {
        heading: "Hemen deneyin",
        tasks: [
            {
                title: "24 saatlik tahmini Excel'de dene",
                detail: "Örnek MWh sütununu ve Excel dosyasını kendi şablonunuzda test edin.",
                href: forecastFilePath,
            },
            hasKupstGuide
                ? {
                      title: "KÜPST ve dengesizliği hesapla",
                      detail: "Plandan sapmanın ve dengesizliğin bir saatlik bedelini TL olarak görün.",
                      href: kupstPath,
                  }
                : {
                      title: "Bulutun üretime etkisini gör",
                      detail: "Kırpılan gücün buluttan gelen kaybın ne kadarını karşıladığını görün.",
                      href: clippingLabPath,
                  },
            {
                title: "Arıza oldu: kime, kaça kadar?",
                detail: "Haber verilecek yeri, hâlâ düzeltilebilen saatleri ve hazır mesajı alın.",
                href: marketPages.outageCalculator.path,
            },
        ],
    };
}

async function DecisionStrip({ language }: { language: PublicLanguage }) {
    const { heading, tasks } = await decisionTasks(language);
    return (
        <section
            className={stripStyles.taskStrip}
            aria-labelledby="home-decision-strip"
            data-testid="home-decision-strip"
        >
            <h2 id="home-decision-strip">{heading}</h2>
            <div className={stripStyles.tasks}>
                {tasks.map(({ title, detail, href }) => (
                    <a key={href} href={href} className={stripStyles.taskLink}>
                        <article className={stripStyles.taskCard}>
                            <h3>
                                {title} <span aria-hidden="true">→</span>
                            </h3>
                            <p>{detail}</p>
                        </article>
                    </a>
                ))}
            </div>
        </section>
    );
}

function AccuracyInBrief({ language }: { language: PublicLanguage }) {
    if (!kgupAccuracyFile) return null;
    const copy = kgupAccuracyCopy(language);
    const { modelCloser, plantsCompared, firstDay, lastDay } =
        accuracyFrom(kgupAccuracyFile);
    return (
        <div className={styles.record}>
            <p>
                <strong>{`${modelCloser}/${plantsCompared}`}</strong>{" "}
                {copy.inBrief}
            </p>
            <a href={kgupAccuracyPath(language)}>
                {copy.results(dayRange(language, firstDay, lastDay))}{" "}
                <span aria-hidden="true">→</span>
            </a>
        </div>
    );
}

export async function HomePage({ language }: { language: PublicLanguage }) {
    const copy = homeCopy[language];
    const tr = language === "tr";
    const requestHeaders = await headers();
    const place = resolveVisitorPlace({
        country: requestHeaders.get("cf-ipcountry"),
        city: requestHeaders.get("cf-ipcity"),
        region: requestHeaders.get("cf-region"),
        latitude: requestHeaders.get("cf-iplatitude"),
        longitude: requestHeaders.get("cf-iplongitude"),
        timezone: requestHeaders.get("cf-timezone"),
    });
    const { phone, address, country, email } = operatorDetails;
    return (
        <SiteShell language={language}>
            <main id="main-content" tabIndex={-1} className={styles.home}>
                <link
                    rel="stylesheet"
                    href={
                        "/solar/scenes.css?v=" +
                        (process.env.NEXT_PUBLIC_APP_BUILD ?? "dev")
                    }
                    precedence="default"
                />
                <Opening
                    tr={tr}
                    finderCopy={plantFinderCopy[language]}
                    place={place}
                    initial={new Date().getTime()}
                    contact={
                        <address>
                            {address[language]}, {country}{" "}
                            {phone && (
                                <a href={"tel:" + phone.replaceAll(" ", "")}>
                                    {phone}
                                </a>
                            )}
                            <ContactEmail label={email} />
                        </address>
                    }
                    lead={
                        <>
                            <h1>
                                {copy.title} <em>{copy.accent}</em>
                            </h1>
                            <p className={styles.intro}>{copy.intro}</p>
                        </>
                    }
                    elsewhere={
                        !tr && (
                            <p className={styles.ext}>
                                Plant outside Türkiye?{" "}
                                <ContactEmail label="Write to us" />
                            </p>
                        )
                    }
                >
                    <HomeStory language={language} />
                    <section id="comparison" className={styles.proof}>
                        <div className={styles.pHead}>
                            <h2>{copy.comparison}</h2>
                            <AccuracyInBrief language={language} />
                        </div>
                        <ComparisonExample tr={tr} />
                        <p className={styles.proofRequest}>
                            <a href={proofRequestPath(language)}>
                                {copy.proofRequestLink}{" "}
                                <span aria-hidden="true">→</span>
                            </a>
                            <a href={trialPaths[language]}>
                                {copy.trialLink}{" "}
                                <span aria-hidden="true">→</span>
                            </a>
                        </p>
                    </section>
                    <MarketDay
                        tr={tr}
                        steps={copy.steps}
                        title={copy.process}
                    />
                    <div className={styles.res}>
                        <section className={styles.req}>
                            <h2>{copy.requirements}</h2>
                            <div className={styles.needs}>
                                {copy.plants.map(([title, text, cost]) => (
                                    <article key={title}>
                                        <h3>{title}</h3>
                                        {cost && <p>{cost}</p>}
                                        <p>{text}</p>
                                    </article>
                                ))}
                            </div>
                            <div className={styles.deliveryBlock}>
                                <h3>{copy.deliveryTitle}</h3>
                                <table className={styles.deliveryTable}>
                                    <tbody>
                                        {copy.delivery.map(
                                            ([label, detail]) => (
                                                <tr key={label}>
                                                    <th scope="row">{label}</th>
                                                    <td>{detail}</td>
                                                </tr>
                                            ),
                                        )}
                                    </tbody>
                                </table>
                            </div>
                            <p className={styles.offer}>{copy.offer}</p>
                            <p className={styles.portfolioContact}>
                                <a href={publicPath(language, "contact")}>
                                    {copy.portfolioContact}
                                </a>
                            </p>
                        </section>
                        <DecisionStrip language={language} />
                    </div>
                    <section className={styles.vision} data-home-plans="">
                        <div className={styles.wrap}>
                            <div className={styles.visionHead}>
                                <h2>{copy.future}</h2>
                                <p>{copy.direction}</p>
                            </div>
                            <ol className={styles.plans}>
                                {copy.plans.map(([name, detail]) => (
                                    <li key={name}>
                                        <strong>{name}</strong>
                                        <span>{detail}</span>
                                    </li>
                                ))}
                            </ol>
                        </div>
                    </section>
                </Opening>
            </main>
        </SiteShell>
    );
}
