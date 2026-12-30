import { guidePath, instrumentSlugs, kupstPath } from "@/lib/content/paths";
import {
    forecastFilePath,
    forecastFileStructuredGraph,
    forecastFileUpdated,
} from "@/lib/forecast-file-metadata";
import { marketPages } from "@/lib/public-metadata";
import { CalculatorPage } from "./calculator-page";
import { ForecastFileStage } from "./instruments/forecast-file/stage";

const kgupGuidePath = guidePath(instrumentSlugs["kgup-instrument"]);

const tocItems = [
    { id: "tahmin-dosyasi-testi", title: "24 saatlik sütun ve Excel testi" },
    { id: "sablon-hatalari", title: "Şablona yapıştırırken en sık 4 hata" },
    { id: "ilgili-rehberler", title: "İlgili rehberler ve araçlar" },
] as const;

const relatedLinks = [
    {
        href: kgupGuidePath,
        title: "Üretim planı (KGÜP) saatleri",
        description:
            "Şu anda hangi saatlerin satış ve plan kapısı açık, görün.",
    },
    {
        href: kupstPath,
        title: "Plandan sapma bedeli (KÜPST) hesaplayıcı",
        description: "Plandan sapmanın saatlik tutarını hesaplayın.",
    },
    {
        href: marketPages.outageCalculator.path,
        title: "Arıza: kime, kaça kadar?",
        description:
            "Kime haber vereceğinizi ve düzeltilebilen saatleri görün.",
    },
] as const;

export function ForecastFilePage() {
    return (
        <CalculatorPage
            currentPath={forecastFilePath}
            structuredData={forecastFileStructuredGraph()}
            toc={tocItems}
            title="Excel'de 24 saatlik tahmin"
            titleAccent="sütununu deneyin"
            meta={
                <span>
                    Güncellendi:{" "}
                    <time dateTime={forecastFileUpdated}>29 Aralık 2026</time>
                </span>
            }
            lead={
                <p>
                    Örnek 24 saatlik sütunu Excel&apos;inizden geçirip geri
                    yapıştırın; biçim hatasını görün.
                </p>
            }
            instrument={<ForecastFileStage />}
            sections={
                <section id="sablon-hatalari">
                    <h2>Şablona yapıştırırken en sık 4 hata</h2>
                    <ul>
                        <li>
                            <strong>Virgül / nokta karışması:</strong> Türkçe{" "}
                            <code>5,729</code>, İngilizce Excel&apos;de binlik
                            okunup <strong>5.729 MWh</strong> (1.000 katı)
                            olabilir.
                        </li>
                        <li>
                            <strong>Başlık satırıyla 1 satır kayma:</strong>{" "}
                            Başlık veri hücresine yapışırsa 08:00 tahmini
                            09:00&apos;a kayar.
                        </li>
                        <li>
                            <strong>MWh / kWh 1.000× farkı:</strong> Şablon kWh
                            beklerken MWh yapıştırmak toplamı bin kat
                            değiştirir.
                        </li>
                        <li>
                            <strong>
                                0,1 MWh gün öncesi piyasa (GÖP) yuvarlaması:
                            </strong>{" "}
                            Teklif adımına yuvarlama bozulmadan ayrılır; günlük
                            toplam farkı gösterilir.
                        </li>
                    </ul>
                </section>
            }
            related={{
                id: "ilgili-rehberler",
                title: "İlgili rehberler ve araçlar",
                items: relatedLinks,
            }}
        />
    );
}
