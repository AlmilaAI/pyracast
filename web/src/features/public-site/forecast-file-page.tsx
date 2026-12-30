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
        title: "KGÜP ve piyasa saatleri",
        description:
            "Şu anda hangi saatlerin satış (GİP) ve plan (KGÜP) kapılarının açık olduğunu görün.",
    },
    {
        href: kupstPath,
        title: "KÜPST hesaplayıcı",
        description:
            "Plandan sapmanın güncel taban fiyat ve toleransla saatlik tutarını hesaplayın.",
    },
    {
        href: marketPages.outageCalculator.path,
        title: "Arıza: kime, kaça kadar?",
        description:
            "Kime haber vereceğinizi ve hangi saatin hâlâ düzeltilebileceğini görün.",
    },
] as const;

export function ForecastFilePage() {
    return (
        <CalculatorPage
            currentPath={forecastFilePath}
            structuredData={forecastFileStructuredGraph()}
            toc={tocItems}
            title="Tahmini Excel'de"
            titleAccent="dene."
            meta={
                <>
                    <span>
                        Güncellendi:{" "}
                        <time dateTime={forecastFileUpdated}>
                            29 Aralık 2026
                        </time>
                    </span>
                    <span>
                        24 saatlik MWh sütunu · Gerçek .xlsx çıktısı · Tarayıcı
                        içi doğrulama
                    </span>
                </>
            }
            lead={
                <p>
                    Sabah GÖP ve KGÜP teklif şablonunuza yapıştırmak istediğiniz
                    24 saatlik MWh sütununu ve günlük e-postayla gelen gerçek
                    Excel dosyasını hesap açmadan kendi sayfanızda deneyin.
                    Sütunu geri yapıştırdığınızda ondalık/binlik bozulması, 1
                    satır kayma, 1.000× birim farkı veya yuvarlama kayması
                    anında görünür.
                </p>
            }
            instrument={<ForecastFileStage />}
            sections={
                <section id="sablon-hatalari">
                    <h2>Şablona yapıştırırken en sık 4 hata</h2>
                    <p>
                        Pyracast&apos;te «24 saati kopyala» düğmesi 00:00–23:00
                        Türkiye saatiyle 24 satırlık, virgül ondalıklı ve 3
                        basamaklı MWh sütunu üretir; indirilen Excel dosyası ise
                        gerçek sayısal hücrelerle günlük toplam ve gün ışığı
                        saatlerini içerir. Sabah teklif akışında dört hata en
                        sık sorun çıkarır:
                    </p>
                    <ul>
                        <li>
                            <strong>
                                Türkçe virgül / İngilizce nokta karışması:
                            </strong>{" "}
                            Türkçe yerel ayarda <code>5,729</code> olan bir saat
                            İngilizce Excel&apos;de binlik ayıracı olarak okunup{" "}
                            <strong>5.729 MWh</strong> (1.000 katı) hâline
                            gelebilir.
                        </li>
                        <li>
                            <strong>Başlık satırıyla 1 satır kayma:</strong>{" "}
                            Başlık satırı veri hücresine yapışırsa 08:00 tahmini
                            09:00 satırına kayar ve tüm gün sapma yazar.
                        </li>
                        <li>
                            <strong>MWh / kWh 1.000× ölçek farkı:</strong>{" "}
                            Şablon kWh beklerken MWh yapıştırmak veya tersi
                            toplamı bin kat değiştirir.
                        </li>
                        <li>
                            <strong>0,1 MWh GÖP lot yuvarlaması:</strong> Bazı
                            teklif şablonları 3 ondalıklı MWh değerlerini 0,1
                            MWh adımına yuvarlar; doğrulayıcı bunu bozulmadan
                            ayırır ve günlük toplam farkını gösterir.
                        </li>
                    </ul>
                </section>
            }
            related={{
                id: "ilgili-rehberler",
                title: "İlgili rehberler ve araçlar",
                intro: "Teklif saatleri, sapma maliyeti ve arıza sonrası bildirim sırasını incelemek için ilgili araçlara geçin:",
                items: relatedLinks,
            }}
        />
    );
}
