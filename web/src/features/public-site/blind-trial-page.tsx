import {
    blindTrialOtherLanguage,
    blindTrialPaths,
    blindTrialSamples,
    blindTrialUpdated,
} from "@/lib/blind-trial-metadata";
import { tryRequestBundle } from "@/lib/content/request";
import { formatClockMinutes, formatDay, plantDay } from "@/lib/format/time";
import { gateRuleIds, ruleOn, type MarketRule } from "@/lib/market-rules";
import {
    hasTurkishMethodologyGuide,
    methodologyPath,
    turkishMethodologyPath,
} from "@/lib/methodology-metadata";
import { publicPath } from "@/lib/public-metadata";
import { homeCopy, type PublicLanguage } from "./home-copy";
import { SiteShell } from "./site-shell";
import shellStyles from "./public-site.module.css";
import styles from "./blind-trial.module.css";

const EPIAS_OFFERS_URL =
    "https://www.epias.com.tr/gun-oncesi-piyasasi/surecler/";
const EPIAS_PLANS_URL = "https://www.epias.com.tr/dgp-sureci/";
const USNO_SUN_URL = "https://aa.usno.navy.mil/data/RS_OneYear";
const IEA_TASK36_URL =
    "https://iea-wind.org/wp-content/uploads/2022/06/IEAWind_Task36_Recommended_Practice_Part2_2nd_Edition_public.pdf#page=33";

type PageCopy = {
    title: string;
    intro: string;
    cardAria: string;
    cardHeading: string;
    cardBody: string;
    downloadLabel: string;
    downloadMeta: string;
    sec1Title: string;
    s1PointLead: string;
    s1PointBody: string;
    s1HistLead: string;
    s1HistBody: string;
    readinessLabelTrGuide: string;
    readinessLabelFallback: string;
    s1SunLead: string;
    s1SunBefore: string;
    s1SunLink: string;
    s1SunAfter: string;
    s1OutageLead: string;
    s1OutageBody: string;
    outageLabelTrGuide: string;
    outageLabelFallback: string;
    offersName: string;
    planName: string;
    tzSuffix: string;
    unavailableNotice: string;
    offersSourceLabel: string;
    planSourceLabel: string;
    gateNote: string;
    sec2Title: string;
    s2FreezeLead: string;
    s2FreezeBody: string;
    s2ArchiveLead: string;
    s2ArchiveBody: string;
    s2BoundaryLead: string;
    s2BoundaryBody: string;
    sec3Title: string;
    s3DeliveryLead: string;
    s3DeliveryBody: string;
    s3MetricsLead: string;
    s3MetricsBody: string;
    s3WorstLead: string;
    s3WorstBody: string;
    protocolLabelTrGuide: string;
    protocolLabelFallback: string;
    closingPrefix: string;
};

const PAGE_COPY: Record<PublicLanguage, PageCopy> = {
    en: {
        title: "30-day blind forecast trial",
        intro: "Test whether the forecast improves your next-day offers or first production plan in one local Excel workbook. You keep every original file; nothing is uploaded or scored online.",
        cardAria: "Trial workbook",
        cardHeading: "Local scoring workbook (.xlsx)",
        cardBody:
            "Summary, Days and Hours sheets; 30 consecutive days, up to 720 keyed hour rows, macro-free formulas with no external links. Shaded cells are inputs; white cells calculate automatically.",
        downloadLabel: "Download workbook (English .xlsx)",
        downloadMeta: "MWh · Türkiye time (UTC+3)",
        sec1Title: "1. Setup (before day one)",
        s1PointLead: "Window and meter point:",
        s1PointBody:
            "Lock 30 consecutive delivery dates, one measurement point (grid export or inverter AC) and one verified meter source before day one. Use settled UEVM injection for grid export, a verified meter for inverter AC, or the verified export series for a signed-flow meter.",
        s1HistLead: "History and dry run:",
        s1HistBody:
            "Share pre-trial history during normal onboarding, agree how both forecasts receive known outages, and confirm an eligible daily email with a usable attachment before your cutoff in a pre-trial run. ",
        readinessLabelTrGuide: "Readiness thresholds (in Turkish)",
        readinessLabelFallback: "Measurement guide (English fallback)",
        s1SunLead: "Independent daylight bounds:",
        s1SunBefore:
            "Lock an independent astronomical sunrise/sunset source for the site before opening forecasts (",
        s1SunLink: "USNO astronomical tables",
        s1SunAfter:
            "). Score every Türkiye hour with positive daylight overlap, including boundary hours, keyed by interval start (08:00 = 08:00–09:00). Enter the first daylight hour and last daylight hour start explicitly on Days.",
        s1OutageLead: "Outage and exclusion rule:",
        s1OutageBody:
            "Apply the same operational rule to both sides: one restricted quarter excludes the whole hour and a faulty meter zero is unavailable, while a recorded outage or grid limit alone leaves the hour eligible with a valid reading, including actual zero. Log the reason on Hours even for excluded hours. ",
        outageLabelTrGuide: "Outages and limits (in Turkish)",
        outageLabelFallback: "Outage separation (English fallback)",
        offersName: "GÖP day-ahead offer close",
        planName: "First KGÜP plan notice",
        tzSuffix: " (Türkiye time, UTC+3) · ",
        unavailableNotice:
            "Current rule clock unavailable — check the official source: ",
        offersSourceLabel: "EPİAŞ offers",
        planSourceLabel: "EPİAŞ plans",
        gateNote:
            "Pick one ordinary D−1 cutoff for your decision and enter it once in the workbook. Keep that pre-agreed trial cutoff even when mail is delayed or the market extends its gate.",
        sec2Title: "2. Daily entry (each D−1)",
        s2FreezeLead: "Freeze yours before looking:",
        s2FreezeBody:
            "Each D−1, freeze and retain your own forecast file before first viewing Pyracast in any channel, including previews. Both freeze and inbox arrival must be dated D−1 and precede the cutoff. Daily mail is scheduled from 09:00 onward; it may arrive unopened before you freeze your file. Later KGÜP edits leave your frozen file intact.",
        s2ArchiveLead: "Archive D−1’s regular attachment:",
        s2ArchiveBody:
            "Inbox arrival governs delivery. Archive D−1’s regular email and dated attachment for D. Under Hourly values, read the block dated D and its first Forecast column, checking the unit in its header (divide kWh by 1,000 for MWh). Update attachments carry an extra time suffix (-HHMM). Later emails, outage-scenario switches, exports and web screens cannot replace that attachment. A mail without usable figures for D counts as missing even when its arrival time is known.",
        s2BoundaryLead: "Boundary hours and gaps:",
        s2BoundaryBody:
            "The email attachment can omit leading or trailing daylight hours whose forecast rounds to zero. Leave absent values blank rather than entering zero so they stay outside both scores and remain visible as forecast gaps in coverage.",
        sec3Title: "3. Reading the result",
        s3DeliveryLead: "Delivery and blinding:",
        s3DeliveryBody:
            "A missing or late forecast on either side (equal-to-cutoff counts as late), or equal freeze/view, earlier viewing or unverified chronology, drops the day from both scores. On-time, late and missing days are reported per side out of 30, with pending and invalid records separate from confirmed misses. An on-time partial file with at least one usable daylight forecast qualifies for delivery and scores its common rows.",
        s3MetricsLead: "Common hours and metrics:",
        s3MetricsBody:
            "Within an eligible day, a unique daylight key scores only when all three energies are numeric, nonnegative and unexcluded. Duplicate hours are flagged and excluded from both scores, and unentered rows still reduce coverage. For each common hour the sheet reports |forecast − meter| in MWh, and for each day and the full trial it reports MAE per scored hour and 100 × sum(|error|) / sum(meter). The percentage stays unavailable (—) at zero production, and both stay unavailable with no pairs.",
        s3WorstLead: "Worst three days and limits:",
        s3WorstBody:
            "Summary lists each side’s worst three scored days by unrounded daily MAE (earlier date first on ties) with coverage; filter Hours by date to inspect both hourly error series side by side. Thirty days tests workflow, delivery and gross error — without annual extrapolation, a win guarantee or a delivery promise.",
        protocolLabelTrGuide: "Blind-trial protocol section (in Turkish)",
        protocolLabelFallback: "How we measure forecasts (English fallback)",
        closingPrefix:
            "The workbook runs entirely locally; if you have questions, ",
    },
    tr: {
        title: "30 günlük kör tahmin denemesi",
        intro: "Tahminin ertesi gün tekliflerinizi veya ilk üretim planınızı iyileştirip iyileştirmediğini kendi bilgisayarınızda, tek Excel çalışma kitabında sınayın. Ham dosyalar sizde kalır; veri yüklemesi veya çevrimiçi puanlama yoktur.",
        cardAria: "Çalışma kitabı",
        cardHeading: "Yerel puanlama çalışma kitabı (.xlsx)",
        cardBody:
            "Özet, Günler ve Saatler sayfaları; 30 ardışık gün, 720 saat satırı, makrosuz ve harici bağlantısız formüller. Giriş hücreleri gölgeli, hesaplanan hücreler beyazdır.",
        downloadLabel: "Çalışma kitabını indir (Türkçe .xlsx)",
        downloadMeta: "MWh · Türkiye saati (UTC+3)",
        sec1Title: "1. Başlangıç (1. günden önce)",
        s1PointLead: "Dönem ve ölçüm noktası:",
        s1PointBody:
            "30 ardışık teslim tarihini, tek ölçüm noktasını (şebeke verişi veya inverter AC) ve doğrulanmış sayaç kaynağını baştan kilitleyin. Şebeke verişinde kesinleşmiş UEVM verişini, diğer noktalarda doğrulanmış sayacı, işaretli akış sayacında doğrulanmış veriş serisini kullanın.",
        s1HistLead: "Geçmiş ve ön deneme:",
        s1HistBody:
            "Geçmiş üretimi olağan kurulumda paylaşın, bilinen duruşların iki tahmine nasıl iletileceğini baştan belirleyin ve deneme başlamadan önce seçilen kesimden önce kullanılabilir ekli bir günlük e-postanın ulaştığını doğrulayın. ",
        readinessLabelTrGuide: "Hazırlık ve veri eşikleri",
        readinessLabelFallback: "Ölçüm kılavuzu (İngilizce)",
        s1SunLead: "Bağımsız gün ışığı sınırları:",
        s1SunBefore:
            "Tahminleri açmadan önce saha koordinatları için bağımsız bir gün doğumu/batımı kaynağı seçin (",
        s1SunLink: "USNO astronomi tabloları",
        s1SunAfter:
            "). Gün ışığıyla pozitif örtüşen her Türkiye saatini sınır saatleri dahil puanlayın; anahtar saat başlangıcıdır (08:00 = 08:00–09:00). Günler sayfasında ilk gün ışığı saatini ve son gün ışığı saat başlangıcını açıkça girin.",
        s1OutageLead: "Duruş ve dışlama kuralı:",
        s1OutageBody:
            "Kılavuzdaki işletme kuralını iki tarafa aynı uygulayın: kısıtlı tek çeyrek tüm saati dışlar, arızalı sayaç sıfırı eksik sayılır; kayıtlı duruş veya şebeke sınırı tek başına geçerli okumalı saati (gerçek sıfır dahil) puan dışı bırakmaz. Dışlanan saatlerde de nedeni Saatler sayfasına yazın. ",
        outageLabelTrGuide: "Duruşlar ve sınırlar",
        outageLabelFallback: "Duruş ayrımı (İngilizce)",
        offersName: "GÖP teklif kapanışı",
        planName: "İlk KGÜP bildirimi",
        tzSuffix: " (Türkiye saati, UTC+3) · ",
        unavailableNotice:
            "Güncel kural saati şu an okunamadı — resmi kaynağı denetleyin: ",
        offersSourceLabel: "EPİAŞ GÖP süreçleri",
        planSourceLabel: "EPİAŞ DGP ve plan süreçleri",
        gateNote:
            "Kararınıza uygun tek olağan D−1 kesim saatini seçip çalışma kitabına bir kez yazın. E-posta gecikse veya piyasa kapısı uzatılsa bile baştan kararlaştırılan deneme kesimini değiştirmeyin.",
        sec2Title: "2. Her gün (D−1 kaydı)",
        s2FreezeLead: "Önce kendi tahmininizi dondurun:",
        s2FreezeBody:
            "Her D−1 günü, Pyracast’i önizlemeler dahil hiçbir kanalda açmadan önce kendi tahmin dosyanızı dondurup saklayın. Dondurma ve e-posta alım zamanı D−1 tarihli olmalı ve seçilen kesimden önce gelmelidir. Günlük e-posta 09:00 ve sonrasında gönderilir; e-posta siz dosyanızı dondurmadan önce açılmadan gelen kutusuna düşebilir. Sonradan yapılan KGÜP düzeltmeleri dondurulmuş dosyanızı değiştirmez.",
        s2ArchiveLead: "Özgün D−1 ekini arşivleyin:",
        s2ArchiveBody:
            "Teslimi alıcının gelen kutusuna ulaşma zamanı belirler. D−1 olağan e-postasını ve D tarihli ekini saklayın. Saatlik değerler bölümünde D tarihli bloğu ve ilk Tahmin sütununu alın; başlığındaki birimi denetleyin (kWh ise 1.000’e bölerek MWh’ye çevirin). Güncelleme ekleri fazladan saat eki (-SSDD) taşır. Sonraki e-postalar, duruş senaryosu seçicileri, dışa aktarmalar ve ekran görünümleri özgün ekin yerine geçmez. Ulaşma zamanı bilinse bile D için kullanılabilir sayı içermeyen e-posta eksik tahmin sayılır.",
        s2BoundaryLead: "Sınır saatleri ve boşluklar:",
        s2BoundaryBody:
            "E-posta eki, tahmini sıfıra yuvarlanan ilk veya son gün ışığı saatlerini listeden çıkarabilir. Bu satırları sıfırla doldurmayın; boş bırakın ki iki puanın da dışında kalsın ve kapsamda tahmin boşluğu olarak görünsün.",
        sec3Title: "3. Sonucu okuma",
        s3DeliveryLead: "Teslim ve körlük kuralları:",
        s3DeliveryBody:
            "İki taraftan birinde eksik veya geç tahmin (kesime eşit zaman geç sayılır) ya da eşit/erken açma ve doğrulanmamış zaman sırası varsa o gün iki tarafın puanından da düşer. Zamanında, geç ve eksik günler taraf başına 30 üzerinden ayrıca sayılır; bekleyen ve geçersiz kayıtlar doğrulanmış eksiklerden ayrı tutulur. En az bir kullanılabilir gün ışığı tahmini içeren zamanında kısmi dosya teslim sayılır ve ortak satırlarında puanlanır.",
        s3MetricsLead: "Ortak saatler ve ölçüler:",
        s3MetricsBody:
            "Uygun günde yalnızca üç enerjinin de sayısal, negatif olmayan ve dışlanmamış olduğu benzersiz gün ışığı saatleri puanlanır. Yinelenen saatler hata olarak işaretlenir ve iki puana da girmez; hiç girilmeyen satırlar kapsam açığında görünür. Her ortak saatte MWh cinsinden |tahmin − sayaç|, gün ve dönem için puanlanan saat başına MAE ve 100 × toplam(|hata|) / toplam(sayaç) hesaplanır. Sıfır üretimde yüzde, eşleşen saat yoksa iki ölçü de boş (—) kalır.",
        s3WorstLead: "En kötü üç gün ve sınır:",
        s3WorstBody:
            "Özet sayfası iki taraf için yuvarlanmamış günlük MAE’ye göre en kötü üç puanlanan günü (eşitlikte erken tarih önce) kapsamıyla gösterir; Saatler sayfasını tarihe göre filtreleyerek iki tarafın saatlik hatalarını yan yana inceleyin. 30 gün iş akışını, teslimi ve belirgin hata farkını sınamak içindir; yıllık çıkarım, kazanma garantisi veya teslim vaadi içermez.",
        protocolLabelTrGuide: "Kör deneme kuralları (kılavuz)",
        protocolLabelFallback: "Ölçüm kuralları kılavuzu (İngilizce)",
        closingPrefix: "Tam çalışma kitabı yerel çalışır; sorunuz olursa ",
    },
};

function clockRuleText(rule: MarketRule | undefined): string | null {
    if (!rule || rule.unit !== "clockMinutes") return null;
    return formatClockMinutes(rule.value);
}

function resolveGates(
    bundle: Awaited<ReturnType<typeof tryRequestBundle>>,
    today: string,
) {
    const rules = bundle?.ruleData.rules;
    const offersRule = rules
        ? ruleOn(rules, gateRuleIds.offers, today)
        : undefined;
    const planRule = rules ? ruleOn(rules, gateRuleIds.plan, today) : undefined;
    return {
        offersClock: clockRuleText(offersRule),
        planClock: clockRuleText(planRule),
        offersSourceUrl: offersRule?.source.url ?? EPIAS_OFFERS_URL,
        planSourceUrl: planRule?.source.url ?? EPIAS_PLANS_URL,
    };
}

function GateRow({
    name,
    gateKey,
    clock,
    tzSuffix,
    unavailableNotice,
    sourceUrl,
    sourceLabel,
}: {
    name: string;
    gateKey: "offers" | "plan";
    clock: string | null;
    tzSuffix: string;
    unavailableNotice: string;
    sourceUrl: string;
    sourceLabel: string;
}) {
    return (
        <div>
            <dt>{name}</dt>
            <dd>
                {clock ? (
                    <>
                        <strong data-gate={gateKey}>{`D−1 ${clock}`}</strong>
                        {tzSuffix}
                    </>
                ) : (
                    <span data-gate={`${gateKey}-unavailable`}>
                        {unavailableNotice}
                    </span>
                )}
                <a href={sourceUrl} rel="noopener noreferrer">
                    {sourceLabel}
                </a>
            </dd>
        </div>
    );
}

export async function BlindTrialPage({
    language,
}: {
    language: PublicLanguage;
}) {
    const bundle = await tryRequestBundle();
    const today = plantDay("Europe/Istanbul");
    const gates = resolveGates(bundle, today);
    const hasTrGuide = hasTurkishMethodologyGuide(bundle);
    const other = blindTrialOtherLanguage(language);
    const shell = homeCopy[language];
    const t = PAGE_COPY[language];

    const protocolHref = hasTrGuide
        ? `${turkishMethodologyPath}#kor-deneme`
        : methodologyPath;
    const outageHref = hasTrGuide
        ? `${turkishMethodologyPath}#duruslar-ve-sinirlar`
        : `${methodologyPath}#outage-separation`;
    const readinessHref = hasTrGuide
        ? `${turkishMethodologyPath}#saatler-ve-veriler`
        : `${methodologyPath}#cutoff-discipline`;

    const readinessLabel = hasTrGuide
        ? t.readinessLabelTrGuide
        : t.readinessLabelFallback;
    const outageLabel = hasTrGuide
        ? t.outageLabelTrGuide
        : t.outageLabelFallback;
    const protocolLabel = hasTrGuide
        ? t.protocolLabelTrGuide
        : t.protocolLabelFallback;

    return (
        <SiteShell
            language={language}
            page="guide"
            currentPath={blindTrialPaths[language]}
            languageHref={blindTrialPaths[other]}
            adaptiveSurface={false}
        >
            <main
                id="main-content"
                className={shellStyles.legalMain}
                tabIndex={-1}
            >
                <a
                    className={shellStyles.backLink}
                    href={publicPath(language, "home")}
                >
                    <span aria-hidden="true">← </span>
                    {shell.back}
                </a>

                <header className={shellStyles.legalHeader}>
                    <p className={shellStyles.eyebrow}>Pyracast</p>
                    <h1>{t.title}</h1>
                    <div className={shellStyles.legalIntro}>
                        <p>{t.intro}</p>
                    </div>
                    <p className={shellStyles.updated}>
                        {shell.updated}:{" "}
                        <time dateTime={blindTrialUpdated}>
                            {formatDay(language, blindTrialUpdated)}
                        </time>
                    </p>
                </header>

                <aside className={styles.downloadCard} aria-label={t.cardAria}>
                    <h2>{t.cardHeading}</h2>
                    <p>{t.cardBody}</p>
                    <div className={styles.downloadActions}>
                        <a
                            className={styles.downloadButton}
                            href={blindTrialSamples[language]}
                            download
                        >
                            {t.downloadLabel}
                        </a>
                        <span className={styles.downloadMeta}>
                            {t.downloadMeta}
                        </span>
                    </div>
                </aside>

                <div className={shellStyles.legalLayoutSingle}>
                    <div className={shellStyles.legalBody}>
                        <section
                            id="setup"
                            className={shellStyles.legalSection}
                        >
                            <h2>{t.sec1Title}</h2>
                            <ul>
                                <li>
                                    <strong>{t.s1PointLead}</strong>{" "}
                                    {t.s1PointBody}
                                </li>
                                <li>
                                    <strong>{t.s1HistLead}</strong>{" "}
                                    {t.s1HistBody}
                                    <a href={readinessHref}>{readinessLabel}</a>
                                    .
                                </li>
                                <li>
                                    <strong>{t.s1SunLead}</strong>{" "}
                                    {t.s1SunBefore}
                                    <a
                                        href={USNO_SUN_URL}
                                        rel="noopener noreferrer"
                                    >
                                        {t.s1SunLink}
                                    </a>
                                    {t.s1SunAfter}
                                </li>
                                <li>
                                    <strong>{t.s1OutageLead}</strong>{" "}
                                    {t.s1OutageBody}
                                    <a href={outageHref}>{outageLabel}</a>
                                    {" · "}
                                    <a
                                        href={IEA_TASK36_URL}
                                        rel="noopener noreferrer"
                                    >
                                        IEA Wind Task 36, Part 2, Ch. 5
                                    </a>
                                    .
                                </li>
                            </ul>

                            <dl className={styles.gateList} data-trial-gates="">
                                <GateRow
                                    name={t.offersName}
                                    gateKey="offers"
                                    clock={gates.offersClock}
                                    tzSuffix={t.tzSuffix}
                                    unavailableNotice={t.unavailableNotice}
                                    sourceUrl={gates.offersSourceUrl}
                                    sourceLabel={t.offersSourceLabel}
                                />
                                <GateRow
                                    name={t.planName}
                                    gateKey="plan"
                                    clock={gates.planClock}
                                    tzSuffix={t.tzSuffix}
                                    unavailableNotice={t.unavailableNotice}
                                    sourceUrl={gates.planSourceUrl}
                                    sourceLabel={t.planSourceLabel}
                                />
                            </dl>
                            <p className={styles.gateNote}>{t.gateNote}</p>
                        </section>

                        <section
                            id="daily"
                            className={shellStyles.legalSection}
                        >
                            <h2>{t.sec2Title}</h2>
                            <ul>
                                <li>
                                    <strong>{t.s2FreezeLead}</strong>{" "}
                                    {t.s2FreezeBody}
                                </li>
                                <li>
                                    <strong>{t.s2ArchiveLead}</strong>{" "}
                                    {t.s2ArchiveBody}
                                </li>
                                <li>
                                    <strong>{t.s2BoundaryLead}</strong>{" "}
                                    {t.s2BoundaryBody}
                                </li>
                            </ul>
                        </section>

                        <section
                            id="result"
                            className={shellStyles.legalSection}
                        >
                            <h2>{t.sec3Title}</h2>
                            <ul>
                                <li>
                                    <strong>{t.s3DeliveryLead}</strong>{" "}
                                    {t.s3DeliveryBody}
                                </li>
                                <li>
                                    <strong>{t.s3MetricsLead}</strong>{" "}
                                    {t.s3MetricsBody}
                                </li>
                                <li>
                                    <strong>{t.s3WorstLead}</strong>{" "}
                                    {t.s3WorstBody}
                                </li>
                            </ul>

                            <div className={styles.linksRow}>
                                <a href={protocolHref}>{protocolLabel}</a>
                                {language === "en" && hasTrGuide && (
                                    <a href={methodologyPath}>
                                        How we measure forecasts (English)
                                    </a>
                                )}
                            </div>
                        </section>

                        <div className={shellStyles.legalContact}>
                            <p>
                                {t.closingPrefix}
                                <a href={publicPath(language, "contact")}>
                                    {shell.contact}
                                </a>
                                .
                            </p>
                        </div>
                    </div>
                </div>
            </main>
        </SiteShell>
    );
}
