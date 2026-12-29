import {
    clippingLabPath,
    clippingLabSources,
    clippingLabStructuredGraph,
    clippingLabUpdated,
} from "@/lib/clipping-lab-metadata";
import { MISSING_RULE_NOTICE } from "@/lib/content/figures";
import { guidePath, instrumentSlugs, kupstPath } from "@/lib/content/paths";
import { tryRequestBundle } from "@/lib/content/request";
import { guideListPath, publicPath } from "@/lib/public-metadata";
import { signUpPath } from "@/lib/sign-up-path";
import { buildMarketTable } from "./instruments/clipping-lab/market-table";
import {
    MARKET_PRESETS,
    evaluateMarketComparison,
    formatTl,
} from "./instruments/clipping-lab/model";
import { ClippingLabStage } from "./instruments/clipping-lab/stage";
import styles from "./instruments/clipping-lab/page.module.css";
import { SiteShell } from "./site-shell";
import { StructuredData } from "./structured-data";

const imbalancePath = guidePath(instrumentSlugs["imbalance-instrument"]);

const tocItems = [
    { id: "kirpma-bulut", title: "Kırpma bulutu nasıl emer?" },
    { id: "kupst-dengesizlik", title: "KÜPST mü pahalı, dengesizlik mi?" },
    { id: "kirpma-neden-korur", title: "Kırpılan güç ile kayıp enerji farkı" },
    {
        id: "taban-ne-zaman-cevirir",
        title: "750 TL tabanı ne zaman öne geçer?",
    },
    { id: "kaynaklar", title: "Kaynaklar ve ilgili hesaplayıcılar" },
];

export function ClippingLabPage() {
    const bundle = tryRequestBundle();
    const table = buildMarketTable(bundle?.ruleData.rules);
    const workedRows = table
        ? [
              {
                  preset: MARKET_PRESETS[0]!,
                  producedMwh: 8,
                  evalState: evaluateMarketComparison("high-ptf", 8, table),
              },
              {
                  preset: MARKET_PRESETS[1]!,
                  producedMwh: 8,
                  evalState: evaluateMarketComparison(
                      "low-ptf-floor",
                      8,
                      table,
                  ),
              },
              {
                  preset: MARKET_PRESETS[2]!,
                  producedMwh: 8,
                  evalState: evaluateMarketComparison("noon-surplus", 8, table),
              },
              {
                  preset: MARKET_PRESETS[2]!,
                  producedMwh: 12,
                  evalState: evaluateMarketComparison(
                      "noon-surplus",
                      12,
                      table,
                  ),
              },
          ]
        : null;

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
            <StructuredData data={clippingLabStructuredGraph()} />
            <SiteShell
                language="tr"
                page="guide"
                currentPath={clippingLabPath}
                languageHref={`${publicPath("en", "home")}?language=en`}
                adaptiveSurface={false}
            >
                <main
                    id="main-content"
                    tabIndex={-1}
                    className={styles.labShell}
                    data-instrument-page=""
                >
                    <nav className={styles.topBar} aria-label="Sayfa gezintisi">
                        <a href={guideListPath}>← Rehberlere dön</a>
                        <details>
                            <summary>Bu sayfada</summary>
                            <ol>
                                {tocItems.map(({ id, title }) => (
                                    <li key={id}>
                                        <a href={`#${id}`}>{title}</a>
                                    </li>
                                ))}
                            </ol>
                        </details>
                    </nav>

                    <div className={styles.intro}>
                        <header>
                            <h1>
                                Kırpma bulutu nasıl emer?{" "}
                                <em>KÜPST mü pahalı, dengesizlik mi?</em>
                            </h1>
                            <div className={styles.metaRow}>
                                <span>
                                    Güncellendi:{" "}
                                    <time dateTime={clippingLabUpdated}>
                                        29 Aralık 2026
                                    </time>
                                </span>
                                <span>
                                    Santral düzeyi kırpma · 2026 EPİAŞ saatleri
                                    · 750 TL taban
                                </span>
                            </div>
                            <p>
                                Yüksek DC/AC oranlı bir güneş santralinde öğle
                                bulutu her zaman üretim kaybına dönüşmez:
                                inverter AC sınırının üzerinde kalan kırpma
                                rezervi, bulut düşüşünü sayaçta hiç görünmeden
                                emebilir. Sapma oluştuğunda ise çoğu saatte asıl
                                yük <strong>dengesizlik</strong> olur; ancak
                                bazı düşük fiyatlı saatlerde KÜPST&apos;ün{" "}
                                <strong>750 TL/MWh taban fiyatı</strong>{" "}
                                sıralamayı tersine çevirebilir.
                            </p>
                        </header>
                    </div>

                    <ClippingLabStage
                        table={table}
                        missingNotice={MISSING_RULE_NOTICE}
                    />

                    <div className={styles.proseLayout}>
                        <nav aria-label="Bu sayfada" className={styles.tocRail}>
                            <strong>Bu sayfada</strong>
                            <ol>
                                {tocItems.map(({ id, title }) => (
                                    <li key={id}>
                                        <a href={`#${id}`}>{title}</a>
                                    </li>
                                ))}
                            </ol>
                        </nav>

                        <article className={styles.proseBody}>
                            <section id="kirpma-neden-korur">
                                <h2>Kırpılan güç ile kayıp enerji farkı</h2>
                                <p>
                                    Santralin DC panel gücü, AC bağlantı veya
                                    inverter sınırının üzerinde kurulduğunda
                                    (örneğin 10 MW AC sınırda 14 MWp DC —
                                    santral düzeyinde DC/AC 1,4), açık bir öğle
                                    saatinde tavan üstünde 4,00 MW&apos;a kadar
                                    kırpılan güç oluşur.
                                </p>
                                <ul>
                                    <li>
                                        <strong>
                                            Bulut düşüşü tavanın üstünde
                                            kalırsa:
                                        </strong>{" "}
                                        Öğle vakti %20&apos;lik bir bulut geçişi
                                        DC gücü 13,9 MW&apos;tan 11,1 MW&apos;a
                                        düşürse bile DC güç 10 MW AC sınırının
                                        üzerinde kalır; AC çıkış tam 10,00
                                        MW&apos;ta sabit sürer ve sayaçta kayıp
                                        AC enerji 0,00 MWh olur.
                                    </li>
                                    <li>
                                        <strong>
                                            Sabah, akşam veya derin bulutta
                                            tampon hızla biter:
                                        </strong>{" "}
                                        Aynı %20 bulut saat 09:30&apos;da
                                        geldiğinde geçiş penceresinin büyük
                                        bölümü AC sınırının altında kaldığı için
                                        kırpma tamponu çok sınırlı kalır ve
                                        düşüşün neredeyse tamamı AC MWh kaybına
                                        döner.
                                    </li>
                                    <li>
                                        <strong>Santral düzeyi sınırı:</strong>{" "}
                                        Buradaki eğri santral düzeyinde tek bir
                                        AC tavanını gösterir; tekil inverter
                                        kırpması veya dizi bazlı gölgelenme
                                        modellenmez.
                                    </li>
                                </ul>
                            </section>

                            <section id="taban-ne-zaman-cevirir">
                                <h2>750 TL tabanı ne zaman öne geçer?</h2>
                                <p>
                                    10,0 MWh planlanmış (düzeltilmiş KGÜP) ve
                                    GÖP&apos;te satılmış lisanslı bir GES
                                    saatinde iki ayrı bedel çalışır:{" "}
                                    <strong>KÜPST</strong> net üretimi KGÜP
                                    planına karşı (%8 tolerans aşımında{" "}
                                    <code>max(750 TL, PTF, SMF) × %5</code>),{" "}
                                    <strong>dengesizlik</strong> ise net üretimi
                                    satılan miktara karşı (toleranssız)
                                    fiyatlar.
                                </p>
                                <p>
                                    Yüksek PTF saatlerinde eksik üretimde
                                    dengesizlik net kaybı KÜPST&apos;ün birkaç
                                    katına çıkar. Bazı düşük fiyatlı saatlerde
                                    (örneğin PTF&apos;nin 100–600 TL bandında
                                    kaldığı öğle saatlerinde) dengesizlik düşük
                                    fiyatla kapanırken KÜPST 750 TL tabanından
                                    hesaplanır ve eksik üretimde daha yüksek
                                    kalem olabilir. PTF ve SMF 100 TL eşiğinin
                                    altına indiğinde ise 2026 kademeli
                                    dengesizlik eşiği (V = 100 TL) yeniden
                                    dengesizliği öne çıkarabilir.
                                </p>

                                <h3>
                                    Gerçek 2026 EPİAŞ saatlerinde 10,0 MWh
                                    karşılaştırması (Kasım–Aralık 2026
                                    kuralları)
                                </h3>
                                {workedRows ? (
                                    <table
                                        className={styles.summaryTable}
                                        data-testid="worked-table"
                                    >
                                        <thead>
                                            <tr>
                                                <th>2026 EPİAŞ saati</th>
                                                <th>Net üretim</th>
                                                <th>Dengesizlik net kaybı</th>
                                                <th>KÜPST</th>
                                            </tr>
                                        </thead>
                                        <tbody>
                                            {workedRows.map(
                                                ({
                                                    preset,
                                                    producedMwh,
                                                    evalState,
                                                }) => (
                                                    <tr
                                                        key={`${preset.id}-${producedMwh}`}
                                                    >
                                                        <td>{`${preset.dateLabel} (PTF ${formatTl(preset.dayAheadPrice)}, SMF ${formatTl(preset.systemMarginalPrice)})`}</td>
                                                        <td data-label="Net üretim">
                                                            {`${producedMwh},0 MWh`}
                                                        </td>
                                                        <td data-label="Dengesizlik net kaybı">
                                                            {formatTl(
                                                                evalState.imbalanceNetLoss,
                                                            )}
                                                        </td>
                                                        <td data-label="KÜPST">
                                                            {formatTl(
                                                                evalState.kupstAmount,
                                                            )}
                                                        </td>
                                                    </tr>
                                                ),
                                            )}
                                        </tbody>
                                    </table>
                                ) : (
                                    <p data-testid="worked-table-missing">
                                        {MISSING_RULE_NOTICE}
                                    </p>
                                )}
                            </section>

                            <section id="kaynaklar">
                                <h2>Kaynaklar ve ilgili hesaplayıcılar</h2>
                                <p>
                                    Kendi santralinizin saatlik plan sapmasını
                                    hesaplamak için{" "}
                                    <a href={kupstPath}>
                                        KÜPST hesaplayıcısını
                                    </a>
                                    , satış ve dengeleme grubu etkisini
                                    incelemek için{" "}
                                    <a href={imbalancePath}>
                                        enerji dengesizliği rehberini
                                    </a>{" "}
                                    kullanabilirsiniz.
                                </p>
                                <ol className={styles.sourceList}>
                                    {clippingLabSources.map(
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
                        className={styles.ctaPanel}
                        aria-labelledby="clipping-cta-heading"
                    >
                        <h2 id="clipping-cta-heading">
                            Kendi santralinizde saatlik sapmayı görün
                        </h2>
                        <p>
                            Ücretsiz denemeyle santralinizin ertesi gün
                            tahminini saatlik veya 15 dakikalık alın, geçmiş
                            aylarınızı gerçek üretiminizle yan yana
                            karşılaştırın.
                        </p>
                        <div className={styles.ctaActions}>
                            <a
                                className={styles.ctaPrimary}
                                data-testid="cta-primary"
                                href={signUpPath("tr")}
                            >
                                Ücretsiz deneyin
                            </a>
                            <a className={styles.ctaSecondary} href={kupstPath}>
                                KÜPST hesaplayıcısını aç
                            </a>
                        </div>
                    </section>
                </main>
            </SiteShell>
        </>
    );
}
