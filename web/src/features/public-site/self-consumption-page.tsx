import { guidePath, kupstPath } from "@/lib/content/paths";
import { marketPages } from "@/lib/public-metadata";
import {
    selfConsumptionSources,
    selfConsumptionStructuredGraph,
    selfConsumptionUpdated,
} from "@/lib/self-consumption-metadata";
import { CalculatorPage } from "./calculator-page";
import kit from "./instruments/instrument.module.css";
import styles from "./instruments/self-consumption/page.module.css";
import { SelfConsumptionStage } from "./instruments/self-consumption/stage";

const unlicensed2027Path = `${guidePath("ges-2027-degisiklikleri")}#lisanssiz-santraller`;
const outagePath = marketPages.outageCalculator.path;

const tocItems = [
    { id: "oz-tuketim-araci", title: "Hesaplayıcı" },
    { id: "ornek-hesap", title: "Nasıl çıktı?" },
    { id: "sinirlar-ve-varsayimlar", title: "Sınırlar" },
    { id: "ilgili-rehberler", title: "İlgili araçlar" },
] as const;

const relatedLinks = [
    {
        href: unlicensed2027Path,
        title: "Lisanssız GES 2027 takvimi",
        description:
            "Tüketim birleştirme, SCADA takvimi ve 10 yıl sonrası kurallar.",
    },
    {
        href: outagePath,
        title: "Arıza: kime, kaça kadar?",
        description:
            "Kime haber verileceğini ve hâlâ düzeltilebilen saatleri görün.",
    },
    {
        href: kupstPath,
        title: "Plandan sapma bedeli (KÜPST) hesaplayıcı",
        description:
            "Lisanslı santraller için saatlik sapma ve taban fiyat tutarı.",
    },
] as const;

export function SelfConsumptionPage() {
    return (
        <CalculatorPage
            page="selfConsumptionCalculator"
            currentPath={marketPages.selfConsumptionCalculator.path}
            structuredData={selfConsumptionStructuredGraph()}
            toc={tocItems}
            title="Ek yükü"
            titleAccent="kaçta çalıştırmalı?"
            meta={
                <span>
                    Güncellendi:{" "}
                    <time dateTime={selfConsumptionUpdated}>
                        30 Aralık 2026
                    </time>
                </span>
            }
            instrument={<SelfConsumptionStage />}
            sections={
                <>
                    <section id="ornek-hesap">
                        <h2>Nasıl çıktı?</h2>
                        <p>
                            Örnek tesis: öğlen 600 kW güneş, gün boyu 300 kW
                            sabit yük, 200 kW ek yük (3 saat).
                        </p>
                        <table
                            className={styles.exampleTable}
                            data-testid="worked-example-table"
                        >
                            <thead>
                                <tr>
                                    <th scope="col">Aralık</th>
                                    <th scope="col">Güneş (kW)</th>
                                    <th scope="col">Şebekeden ek çekiş</th>
                                </tr>
                            </thead>
                            <tbody>
                                <tr data-testid="example-row-morning">
                                    <th scope="row">08:00–11:00</th>
                                    <td>200, 300, 420</td>
                                    <td>
                                        <strong>480 kWh</strong>
                                    </td>
                                </tr>
                                <tr data-testid="example-row-midday">
                                    <th scope="row">12:00–15:00</th>
                                    <td>550, 600, 540</td>
                                    <td>
                                        <strong>0 kWh</strong>
                                    </td>
                                </tr>
                            </tbody>
                        </table>
                        <p>
                            12:00–15:00 arasında güneş, 500 kW toplam talebi her
                            saat karşılar.
                        </p>
                    </section>

                    <section id="sinirlar-ve-varsayimlar">
                        <h2>Sınırlar</h2>
                        <ul>
                            <li>
                                <strong>
                                    Brüt güneş üretimi (AC) ve sabit yük:
                                </strong>{" "}
                                Eğri brüt üretimdir, net şebeke verişi değildir.
                                Ek yükü sabit yüke ayrıca eklemeyin.
                            </li>
                            <li>
                                <strong>Saatlik ortalama:</strong> Saat içi
                                bulut ve motor kalkış pikleri düzleşir; batarya
                                ve jeneratör kapsam dışıdır.
                            </li>
                        </ul>

                        <details className={kit.fold}>
                            <summary>Dayanak</summary>
                            <ol className={styles.sources}>
                                {selfConsumptionSources.map(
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
                        </details>
                    </section>
                </>
            }
            related={{
                id: "ilgili-rehberler",
                title: "İlgili araçlar",
                items: relatedLinks,
            }}
        />
    );
}
