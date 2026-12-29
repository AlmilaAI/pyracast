import {
    clippingLabPath,
    clippingLabSources,
    clippingLabStructuredGraph,
    clippingLabUpdated,
} from "@/lib/clipping-lab-metadata";
import { MISSING_RULE_NOTICE } from "@/lib/content/figures";
import { guidePath, instrumentSlugs, kupstPath } from "@/lib/content/paths";
import { tryRequestBundle } from "@/lib/content/request";
import { CalculatorPage } from "./calculator-page";
import { buildMarketTable } from "./instruments/clipping-lab/market-table";
import {
    MARKET_PRESETS,
    evaluateMarketComparison,
    formatTl,
} from "./instruments/clipping-lab/model";
import styles from "./instruments/clipping-lab/page.module.css";
import { ClippingLabStage } from "./instruments/clipping-lab/stage";

const imbalancePath = guidePath(instrumentSlugs["imbalance-instrument"]);

const tocItems = [
    { id: "kirpma-bulut", title: "Kırpma bulutu nasıl emer?" },
    { id: "kupst-dengesizlik", title: "KÜPST mü pahalı, dengesizlik mi?" },
    { id: "kirpma-neden-korur", title: "Kırpılan güç ile kayıp enerji farkı" },
    {
        id: "taban-ne-zaman-cevirir",
        title: "750 TL tabanı ne zaman öne geçer?",
    },
    { id: "kaynaklar", title: "Kaynaklar" },
    { id: "ilgili-hesaplayicilar", title: "İlgili hesaplayıcılar" },
] as const;

const relatedLinks = [
    {
        href: kupstPath,
        title: "KÜPST hesaplayıcı",
        description:
            "Kendi santralinizin saatlik plan sapmasını ve 750 TL taban etkisini hesaplayın.",
    },
    {
        href: imbalancePath,
        title: "Enerji dengesizliği hesaplayıcısı",
        description:
            "Satış ve dengeleme grubu etkisini güncel PTF/SMF saatleriyle inceleyin.",
    },
] as const;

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
        <CalculatorPage
            currentPath={clippingLabPath}
            structuredData={clippingLabStructuredGraph()}
            toc={tocItems}
            title="Kırpma bulutu nasıl emer?"
            titleAccent="KÜPST mü pahalı, dengesizlik mi?"
            meta={
                <>
                    <span>
                        Güncellendi:{" "}
                        <time dateTime={clippingLabUpdated}>
                            29 Aralık 2026
                        </time>
                    </span>
                    <span>
                        Santral düzeyi kırpma · 2026 EPİAŞ saatleri · 750 TL
                        taban
                    </span>
                </>
            }
            lead={
                <p>
                    Yüksek DC/AC oranlı bir güneş santralinde öğle bulutu her
                    zaman üretim kaybına dönüşmez: inverter AC sınırının
                    üzerinde kalan kırpma rezervi, bulut düşüşünü sayaçta hiç
                    görünmeden emebilir. Sapma oluştuğunda ise çoğu saatte asıl
                    yük <strong>dengesizlik</strong> olur; ancak bazı düşük
                    fiyatlı saatlerde KÜPST&apos;ün{" "}
                    <strong>750 TL/MWh taban fiyatı</strong> sıralamayı tersine
                    çevirebilir.
                </p>
            }
            instrument={
                <ClippingLabStage
                    table={table}
                    missingNotice={MISSING_RULE_NOTICE}
                />
            }
            sections={
                <>
                    <section id="kirpma-neden-korur">
                        <h2>Kırpılan güç ile kayıp enerji farkı</h2>
                        <p>
                            Santralin DC panel gücü, AC bağlantı veya inverter
                            sınırının üzerinde kurulduğunda (örneğin 10 MW AC
                            sınırda 14 MWp DC — santral düzeyinde DC/AC 1,4),
                            açık bir öğle saatinde tavan üstünde 4,00 MW&apos;a
                            kadar kırpılan güç oluşur.
                        </p>
                        <ul>
                            <li>
                                <strong>
                                    Bulut düşüşü tavanın üstünde kalırsa:
                                </strong>{" "}
                                Öğle vakti %20&apos;lik bir bulut geçişi DC gücü
                                13,9 MW&apos;tan 11,1 MW&apos;a düşürse bile DC
                                güç 10 MW AC sınırının üzerinde kalır; AC çıkış
                                tam 10,00 MW&apos;ta sabit sürer ve sayaçta
                                kayıp AC enerji 0,00 MWh olur.
                            </li>
                            <li>
                                <strong>
                                    Sabah, akşam veya derin bulutta tampon hızla
                                    biter:
                                </strong>{" "}
                                Aynı %20 bulut saat 09:30&apos;da geldiğinde
                                geçiş penceresinin büyük bölümü AC sınırının
                                altında kaldığı için kırpma tamponu çok sınırlı
                                kalır ve düşüşün neredeyse tamamı AC MWh kaybına
                                döner.
                            </li>
                            <li>
                                <strong>Santral düzeyi sınırı:</strong> Buradaki
                                eğri santral düzeyinde tek bir AC tavanını
                                gösterir; tekil inverter kırpması veya dizi
                                bazlı gölgelenme modellenmez.
                            </li>
                        </ul>
                    </section>

                    <section id="taban-ne-zaman-cevirir">
                        <h2>750 TL tabanı ne zaman öne geçer?</h2>
                        <p>
                            10,0 MWh planlanmış (düzeltilmiş KGÜP) ve
                            GÖP&apos;te satılmış lisanslı bir GES saatinde iki
                            ayrı bedel çalışır: <strong>KÜPST</strong> net
                            üretimi KGÜP planına karşı (%8 tolerans aşımında{" "}
                            <code>max(750 TL, PTF, SMF) × %5</code>),{" "}
                            <strong>dengesizlik</strong> ise net üretimi satılan
                            miktara karşı (toleranssız) fiyatlar.
                        </p>
                        <p>
                            Yüksek PTF saatlerinde eksik üretimde dengesizlik
                            net kaybı KÜPST&apos;ün birkaç katına çıkar. Bazı
                            düşük fiyatlı saatlerde (örneğin PTF&apos;nin
                            100–600 TL bandında kaldığı öğle saatlerinde)
                            dengesizlik düşük fiyatla kapanırken KÜPST 750 TL
                            tabanından hesaplanır ve eksik üretimde daha yüksek
                            kalem olabilir. PTF ve SMF 100 TL eşiğinin altına
                            indiğinde ise 2026 kademeli dengesizlik eşiği (V =
                            100 TL) yeniden dengesizliği öne çıkarabilir.
                        </p>

                        <h3>
                            Gerçek 2026 EPİAŞ saatlerinde 10,0 MWh
                            karşılaştırması (Kasım–Aralık 2026 kuralları)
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
                        <h2>Kaynaklar</h2>
                        <ol>
                            {clippingLabSources.map(({ title, url }) => (
                                <li key={url}>
                                    <a href={url} rel="noopener noreferrer">
                                        {title}
                                    </a>
                                </li>
                            ))}
                        </ol>
                    </section>
                </>
            }
            related={{
                id: "ilgili-hesaplayicilar",
                title: "İlgili hesaplayıcılar",
                items: relatedLinks,
            }}
        />
    );
}
