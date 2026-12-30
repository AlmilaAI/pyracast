import { deviationPath } from "@/lib/deviation-metadata";
import { clippingLabPath } from "@/lib/clipping-lab-metadata";
import { guidePath, instrumentSlugs, kupstPath } from "@/lib/content/paths";
import { tryRequestBundle } from "@/lib/content/request";
import { forecastFilePath } from "@/lib/forecast-file-metadata";
import { plantDay } from "@/lib/format/time";
import {
    calculatorHubPath,
    guideListPath,
    marketPages,
    publicPath,
    siteOrigin,
} from "@/lib/public-metadata";
import {
    hubClippingAnswer,
    hubCostAnswer,
    hubForecastFileAnswer,
    hubKgupGates,
    hubOutageAnswer,
    hubSelfConsumptionAnswer,
} from "./calculator-hub-answers";
import {
    ClippingMiniDrawing,
    CostDrawing,
    ForecastFileMiniDrawing,
    OutageMiniDrawing,
    SelfConsumptionMiniDrawing,
} from "./calculator-hub-drawings";
import { KgupHubRow } from "./calculator-hub-kgup-row";
import styles from "./calculator-hub.module.css";
import { plantFinderCopy } from "./plant-finder-copy";
import { SiteClose } from "./site-close";
import { SiteShell } from "./site-shell";
import { StructuredData } from "./structured-data";

const imbalancePath = guidePath(instrumentSlugs["imbalance-instrument"]);
const kgupPath = guidePath(instrumentSlugs["kgup-instrument"]);
const outagePath = marketPages.outageCalculator.path;
const selfConsumptionPath = marketPages.selfConsumptionCalculator.path;

const hubToolItems = [
    { name: "KÜPST", path: kupstPath },
    { name: "Dengesizlik", path: imbalancePath },
    { name: "Sapma maliyeti", path: deviationPath.tr },
    { name: "KGÜP saatleri", path: kgupPath },
    { name: "Arıza", path: outagePath },
    { name: "Öz tüketim", path: selfConsumptionPath },
    { name: "Kırpma", path: clippingLabPath },
    { name: "Tahmin dosyası", path: forecastFilePath },
] as const;

function CalculatorHubData() {
    const url = `${siteOrigin}${calculatorHubPath}`;
    const collectionPage = {
        "@type": "CollectionPage",
        "@id": `${url}#collection`,
        name: marketPages.calculatorHub.title,
        description: marketPages.calculatorHub.description,
        url,
        inLanguage: "tr",
        isPartOf: { "@id": `${siteOrigin}/#website` },
        publisher: { "@id": `${siteOrigin}/#organization` },
        mainEntity: {
            "@type": "ItemList",
            itemListElement: hubToolItems.map(({ name, path }, index) => ({
                "@type": "ListItem",
                position: index + 1,
                name,
                url: `${siteOrigin}${path}`,
            })),
        },
    };
    const breadcrumbList = {
        "@type": "BreadcrumbList",
        itemListElement: [
            {
                "@type": "ListItem",
                position: 1,
                name: "Ana sayfa",
                item: `${siteOrigin}${publicPath("tr", "home")}`,
            },
            {
                "@type": "ListItem",
                position: 2,
                name: "Hesaplayıcılar",
                item: url,
            },
        ],
    };
    return (
        <StructuredData data={{ "@graph": [collectionPage, breadcrumbList] }} />
    );
}

export async function CalculatorHubPage() {
    const bundle = await tryRequestBundle();
    const rules = bundle?.ruleData.rules ?? null;
    const today = plantDay("Europe/Istanbul");
    const served = Math.floor(new Date().getTime() / 60_000);

    const cost = hubCostAnswer(rules);
    const kgupDated = hubKgupGates(rules, today);
    const outage = hubOutageAnswer(rules, today);
    const selfConsumption = hubSelfConsumptionAnswer();
    const clipping = hubClippingAnswer();
    const forecastFile = hubForecastFileAnswer();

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
            <CalculatorHubData />
            <SiteShell
                language="tr"
                page="calculatorHub"
                currentPath={calculatorHubPath}
                adaptiveSurface={false}
            >
                <main
                    id="main-content"
                    tabIndex={-1}
                    className={styles.page}
                    data-instrument-page=""
                >
                    <link
                        rel="stylesheet"
                        href={
                            "/solar/guides.css?v=" +
                            (process.env.NEXT_PUBLIC_APP_BUILD ?? "dev")
                        }
                        precedence="default"
                    />
                    <header className={styles.hero}>
                        <h1>
                            Güneş santrali <em>hesaplayıcıları</em>
                        </h1>
                        <p>Üyelik gerekmez.</p>
                    </header>

                    <section
                        className={styles.section}
                        aria-labelledby="hub-cost-heading"
                    >
                        <h2
                            id="hub-cost-heading"
                            className={styles.sectionTitle}
                        >
                            Maliyeti hesapla
                        </h2>
                        <div className={styles.sectionBody}>
                            <div className={styles.costGrid}>
                                <div className={styles.costCopy}>
                                    <p className={styles.costQuestion}>
                                        Plan tutmadı. O saat kaça mal oldu?
                                    </p>
                                    <div className={styles.costTotalGroup}>
                                        <span className={styles.costLabel}>
                                            Örnek toplam maliyet
                                        </span>
                                        <p
                                            className={styles.costTotal}
                                            data-testid="hub-cost-total"
                                        >
                                            {cost.totalText}
                                        </p>
                                    </div>
                                    {!cost.priced && (
                                        <p className={styles.costNote}>
                                            Bu dönemin oranı henüz açıklanmadı.
                                        </p>
                                    )}
                                    <div className={styles.costLinks}>
                                        <a
                                            href={imbalancePath}
                                            className={styles.costLink}
                                            data-testid="hub-tool-imbalance"
                                        >
                                            <span
                                                className={styles.costSwatch}
                                                data-look="imbalance"
                                                aria-hidden="true"
                                            />
                                            <span
                                                className={styles.costLinkName}
                                            >
                                                Enerji dengesizliği
                                            </span>
                                            <span
                                                className={
                                                    styles.costLinkAmount
                                                }
                                                data-testid="hub-imbalance-amount"
                                            >
                                                {cost.imbalanceText}
                                            </span>
                                            <span
                                                className={
                                                    styles.costLinkAction
                                                }
                                            >
                                                Hesapla →
                                            </span>
                                        </a>
                                        <a
                                            href={kupstPath}
                                            className={styles.costLink}
                                            data-testid="hub-tool-kupst"
                                        >
                                            <span
                                                className={styles.costSwatch}
                                                data-look="kupst"
                                                aria-hidden="true"
                                            />
                                            <span
                                                className={styles.costLinkName}
                                            >
                                                Plandan sapma bedeli (KÜPST)
                                            </span>
                                            <span
                                                className={
                                                    styles.costLinkAmount
                                                }
                                                data-testid="hub-kupst-amount"
                                            >
                                                {cost.kupstText}
                                            </span>
                                            <span
                                                className={
                                                    styles.costLinkAction
                                                }
                                            >
                                                Hesapla →
                                            </span>
                                        </a>
                                        <a
                                            href={deviationPath.tr}
                                            className={styles.costLink}
                                            data-testid="hub-tool-deviation"
                                        >
                                            <span aria-hidden="true">Σ</span>
                                            <span
                                                className={styles.costLinkName}
                                            >
                                                Günlük ve aylık sapma maliyeti
                                            </span>
                                            <span
                                                className={
                                                    styles.costLinkAction
                                                }
                                            >
                                                Hesapla →
                                            </span>
                                        </a>
                                    </div>
                                    <div className={styles.costMeta}>
                                        <span>{cost.caseLine}</span>
                                        <span>{cost.priceLine}</span>
                                        <span>
                                            Bilgi amaçlıdır; kesin tutar
                                            EPİAŞ&apos;ın uzlaştırma
                                            bildirimindedir.
                                        </span>
                                    </div>
                                </div>
                                <CostDrawing cost={cost} />
                            </div>
                        </div>
                    </section>

                    <section
                        className={styles.section}
                        aria-labelledby="hub-now-heading"
                    >
                        <h2
                            id="hub-now-heading"
                            className={styles.sectionTitle}
                        >
                            Şimdi ne yapabilirim?
                        </h2>
                        <div className={styles.sectionBody}>
                            <KgupHubRow
                                href={kgupPath}
                                served={served}
                                dated={kgupDated}
                            />
                            <a
                                href={outagePath}
                                className={styles.toolRow}
                                data-testid="hub-tool-outage"
                            >
                                <div className={styles.toolBody}>
                                    <span className={styles.toolName}>
                                        Arıza bildirimi{" "}
                                        <span aria-hidden="true">→</span>
                                    </span>
                                    <p className={styles.toolQuestion}>
                                        Arıza oldu. Kime, kaça kadar?
                                    </p>
                                    <p
                                        className={styles.toolAnswer}
                                        data-testid="hub-outage-answer"
                                    >
                                        {outage.answer}
                                    </p>
                                    <p className={styles.toolCase}>
                                        Örnek: {outage.example}
                                    </p>
                                </div>
                                <div className={styles.toolFigure}>
                                    <OutageMiniDrawing outage={outage} />
                                </div>
                            </a>
                        </div>
                    </section>

                    <section
                        className={styles.section}
                        aria-labelledby="hub-use-heading"
                    >
                        <h2
                            id="hub-use-heading"
                            className={styles.sectionTitle}
                        >
                            Üretimi daha iyi kullan
                        </h2>
                        <div className={styles.sectionBody}>
                            <a
                                href={selfConsumptionPath}
                                className={styles.toolRow}
                                data-testid="hub-tool-self-consumption"
                            >
                                <div className={styles.toolBody}>
                                    <span className={styles.toolName}>
                                        Öz tüketim{" "}
                                        <span aria-hidden="true">→</span>
                                    </span>
                                    <p className={styles.toolQuestion}>
                                        Ek yükü kaçta çalıştırmalı?
                                    </p>
                                    <p
                                        className={styles.toolAnswer}
                                        data-testid="hub-self-consumption-answer"
                                    >
                                        {selfConsumption.answer}
                                    </p>
                                    <p className={styles.toolCase}>
                                        Örnek: {selfConsumption.example}
                                    </p>
                                </div>
                                <div className={styles.toolFigure}>
                                    <SelfConsumptionMiniDrawing
                                        sc={selfConsumption}
                                    />
                                </div>
                            </a>
                            <a
                                href={clippingLabPath}
                                className={styles.toolRow}
                                data-testid="hub-tool-clipping"
                            >
                                <div className={styles.toolBody}>
                                    <span className={styles.toolName}>
                                        İnverter kırpması{" "}
                                        <span aria-hidden="true">→</span>
                                    </span>
                                    <p className={styles.toolQuestion}>
                                        Bulut geçti, üretim neden düşmedi?
                                    </p>
                                    <p
                                        className={styles.toolAnswer}
                                        data-testid="hub-clipping-answer"
                                    >
                                        {clipping.answer}
                                    </p>
                                    <p className={styles.toolCase}>
                                        Örnek: {clipping.example}
                                    </p>
                                </div>
                                <div className={styles.toolFigure}>
                                    <ClippingMiniDrawing clip={clipping} />
                                </div>
                            </a>
                        </div>
                    </section>

                    <section
                        className={styles.section}
                        aria-labelledby="hub-file-heading"
                    >
                        <h2
                            id="hub-file-heading"
                            className={styles.sectionTitle}
                        >
                            Dosyamı kontrol et
                        </h2>
                        <div className={styles.sectionBody}>
                            <a
                                href={forecastFilePath}
                                className={styles.toolRow}
                                data-testid="hub-tool-forecast-file"
                            >
                                <div className={styles.toolBody}>
                                    <span className={styles.toolName}>
                                        Tahmin dosyası{" "}
                                        <span aria-hidden="true">→</span>
                                    </span>
                                    <p className={styles.toolQuestion}>
                                        Tahmin dosyası Excel&apos;inize uyuyor
                                        mu?
                                    </p>
                                    <p
                                        className={styles.toolAnswer}
                                        data-testid="hub-forecast-file-answer"
                                    >
                                        {forecastFile.answer}
                                    </p>
                                    <p className={styles.toolCase}>
                                        Örnek: {forecastFile.example}
                                    </p>
                                </div>
                                <div className={styles.toolFigure}>
                                    <ForecastFileMiniDrawing
                                        file={forecastFile}
                                    />
                                </div>
                            </a>
                        </div>
                    </section>

                    <a href={guideListPath} className={styles.guidesRow}>
                        <strong>Rehberler →</strong>
                        <span>
                            KGÜP, KÜPST, dengesizlik ve toplayıcı kuralları
                        </span>
                    </a>

                    <SiteClose tr copy={plantFinderCopy.tr} />
                </main>
            </SiteShell>
        </>
    );
}
