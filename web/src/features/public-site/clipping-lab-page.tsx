import {
    clippingLabPath,
    clippingLabSources,
    clippingLabStructuredGraph,
    clippingLabUpdated,
} from "@/lib/clipping-lab-metadata";
import { guidePath, instrumentSlugs, kupstPath } from "@/lib/content/paths";
import { CalculatorPage } from "./calculator-page";
import kit from "./instruments/instrument.module.css";
import styles from "./instruments/clipping-lab/page.module.css";
import { ClippingLabStage } from "./instruments/clipping-lab/stage";

const imbalancePath = guidePath(instrumentSlugs["imbalance-instrument"]);

const tocItems = [
    { id: "kirpma-bulut", title: "Kırpma ve bulut" },
    { id: "kirpma-neden-korur", title: "Kırpılan güç ile kayıp enerji farkı" },
    { id: "ilgili-hesaplayicilar", title: "İlgili hesaplayıcılar" },
] as const;

const relatedLinks = [
    {
        href: imbalancePath,
        title: "Enerji dengesizliği hesaplayıcısı",
        description:
            "Sayaçta kalan eksikliğin saatlik dengesizlik maliyetini hesaplayın.",
    },
    {
        href: kupstPath,
        title: "KÜPST hesaplayıcı",
        description:
            "Planınızdan toleransı aşan sapmanın saatlik tutarını hesaplayın.",
    },
] as const;

export function ClippingLabPage() {
    return (
        <CalculatorPage
            currentPath={clippingLabPath}
            structuredData={clippingLabStructuredGraph()}
            toc={tocItems}
            title="Bulut geçti,"
            titleAccent="üretim neden düşmedi?"
            meta={
                <span>
                    Güncellendi:{" "}
                    <time dateTime={clippingLabUpdated}>30 Aralık 2026</time>
                </span>
            }
            lead={
                <p>
                    Panel gücü inverter sınırını aşıyorsa öğle bulutunun bir
                    bölümünü zaten kırpılan güç karşılar.
                </p>
            }
            instrument={<ClippingLabStage />}
            sections={
                <section id="kirpma-neden-korur">
                    <h2>Kırpılan güç ile kayıp enerji farkı</h2>
                    <p>
                        10 MW AC sınırda 14 MWp panel gücü (DC/AC 1,4) kuruluysa
                        açık bir öğle saatinde inverter tavanı üzerinde 4
                        MW&apos;a kadar kırpılan güç rezervi oluşur.
                    </p>
                    <ul>
                        <li>
                            <strong>Bulut tavanın üstünde kalırsa:</strong> Öğle
                            %20 bulut panel gücünü 13,9 MW&apos;tan 11,1
                            MW&apos;a indirir; 10 MW AC sınırının altına
                            inmediği için sayaçta kayıp olmaz.
                        </li>
                        <li>
                            <strong>Sabah, akşam veya derin bulutta:</strong>{" "}
                            Panel gücü AC sınırının altına indiğinde kırpma
                            tamponu biter ve kalan düşüş doğrudan MWh kaybına
                            döner.
                        </li>
                        <li>
                            <strong>Santral düzeyi sınırı:</strong> Eğri tek bir
                            AC tavanı varsayar; tekil inverter kırpması ve dizi
                            gölgelenmesi modellenmez.
                        </li>
                    </ul>

                    <details id="kaynaklar" className={kit.fold}>
                        <summary>Dayanak</summary>
                        <ol className={styles.sources}>
                            {clippingLabSources.map(({ title, url }) => (
                                <li key={url}>
                                    <a href={url} rel="noopener noreferrer">
                                        {title}
                                    </a>
                                </li>
                            ))}
                        </ol>
                    </details>
                </section>
            }
            related={{
                id: "ilgili-hesaplayicilar",
                title: "İlgili hesaplayıcılar",
                items: relatedLinks,
            }}
        />
    );
}
