import { guidePath, instrumentSlugs, kupstPath } from "@/lib/content/paths";
import {
    forecastFilePath,
    forecastFileStructuredGraph,
    forecastFileUpdated,
} from "@/lib/forecast-file-metadata";
import { marketPages, publicPath } from "@/lib/public-metadata";
import { signUpPath } from "@/lib/sign-up-path";
import styles from "./instruments/forecast-file/page.module.css";
import { ForecastFileStage } from "./instruments/forecast-file/stage";
import { SiteShell } from "./site-shell";
import { StructuredData } from "./structured-data";

const kgupGuidePath = guidePath(instrumentSlugs["kgup-instrument"]);

const tocItems = [
    { id: "tahmin-dosyasi-testi", title: "24 saatlik sütun ve Excel testi" },
    { id: "sablon-hatalari", title: "Şablona yapıştırırken en sık 4 hata" },
    { id: "ilgili-rehberler", title: "İlgili rehberler ve araçlar" },
];

export function ForecastFilePage() {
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
            <StructuredData data={forecastFileStructuredGraph()} />
            <SiteShell
                language="tr"
                page="guide"
                currentPath={forecastFilePath}
                languageHref={`${publicPath("en", "home")}?language=en`}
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
                    <div data-guide-progress="" aria-hidden="true" />
                    <nav className={styles.bar} aria-label="Sayfa menüsü">
                        <a href={publicPath("tr", "guideIndex")}>
                            ← Tüm rehberler
                        </a>
                        <details>
                            <summary>İçindekiler</summary>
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
                                Tahmini Excel&apos;de <em>dene.</em>
                            </h1>
                            <div className={styles.date}>
                                <span>
                                    Güncelleme:{" "}
                                    <time dateTime={forecastFileUpdated}>
                                        29 Aralık 2026
                                    </time>
                                </span>
                                <span>
                                    24 saatlik MWh sütunu · Gerçek .xlsx çıktısı
                                    · Tarayıcı içi doğrulama
                                </span>
                            </div>
                            <p>
                                Sabah GÖP ve KGÜP teklif şablonunuza yapıştırmak
                                istediğiniz 24 saatlik MWh sütununu ve günlük
                                e-postayla gelen gerçek Excel dosyasını hesap
                                açmadan kendi sayfanızda deneyin. Sütunu geri
                                yapıştırdığınızda ondalık/binlik bozulması, 1
                                satır kayma, 1.000× birim farkı veya yuvarlama
                                kayması anında görünür.
                            </p>
                        </header>
                    </div>

                    <ForecastFileStage />

                    <div className={styles.reading}>
                        <nav
                            aria-label="İçindekiler"
                            className={styles.contents}
                        >
                            <strong>İçindekiler</strong>
                            <ol>
                                {tocItems.map(({ id, title }) => (
                                    <li key={id}>
                                        <a href={`#${id}`}>{title}</a>
                                    </li>
                                ))}
                            </ol>
                        </nav>

                        <article>
                            <section id="sablon-hatalari">
                                <h2>Şablona yapıştırırken en sık 4 hata</h2>
                                <p>
                                    Pyracast&apos;te «24 saati kopyala» düğmesi
                                    00:00–23:00 Türkiye saatiyle 24 satırlık,
                                    virgül ondalıklı ve 3 basamaklı MWh sütunu
                                    üretir; indirilen Excel dosyası ise gerçek
                                    sayısal hücrelerle günlük toplam ve gün
                                    ışığı saatlerini içerir. Sabah teklif
                                    akışında dört hata en sık sorun çıkarır:
                                </p>
                                <ul>
                                    <li>
                                        <strong>
                                            Türkçe virgül / İngilizce nokta
                                            karışması:
                                        </strong>{" "}
                                        Türkçe yerel ayarda <code>5,729</code>{" "}
                                        olan bir saat İngilizce Excel&apos;de
                                        binlik ayıracı olarak okunup{" "}
                                        <strong>5.729 MWh</strong> (1.000 katı)
                                        hâline gelebilir.
                                    </li>
                                    <li>
                                        <strong>
                                            Başlık satırıyla 1 satır kayma:
                                        </strong>{" "}
                                        Başlık satırı veri hücresine yapışırsa
                                        08:00 tahmini 09:00 satırına kayar ve
                                        tüm gün sapma yazar.
                                    </li>
                                    <li>
                                        <strong>
                                            MWh / kWh 1.000× ölçek farkı:
                                        </strong>{" "}
                                        Şablon kWh beklerken MWh yapıştırmak
                                        veya tersi toplamı bin kat değiştirir.
                                    </li>
                                    <li>
                                        <strong>
                                            0,1 MWh GÖP lot yuvarlaması:
                                        </strong>{" "}
                                        Bazı teklif şablonları 3 ondalıklı MWh
                                        değerlerini 0,1 MWh adımına yuvarlar;
                                        doğrulayıcı bunu bozulmadan ayırır ve
                                        günlük toplam farkını gösterir.
                                    </li>
                                </ul>
                            </section>

                            <section id="ilgili-rehberler">
                                <h2>İlgili rehberler ve araçlar</h2>
                                <p>
                                    Teklif saatleri, sapma maliyeti ve arıza
                                    sonrası bildirim sırasını incelemek için
                                    ilgili araçlara geçin:
                                </p>
                                <div className={styles.crossLinks}>
                                    <a
                                        className={styles.crossLinkCard}
                                        href={kgupGuidePath}
                                    >
                                        <strong>
                                            KGÜP ve piyasa{" "}
                                            <span className={styles.nowrap}>
                                                {"saatleri\u00a0→"}
                                            </span>
                                        </strong>
                                        <span>
                                            Şu anda hangi saatlerin satış (GİP)
                                            ve plan (KGÜP) kapılarının açık
                                            olduğunu görün.
                                        </span>
                                    </a>
                                    <a
                                        className={styles.crossLinkCard}
                                        href={kupstPath}
                                    >
                                        <strong>
                                            KÜPST{" "}
                                            <span className={styles.nowrap}>
                                                {"hesaplayıcı\u00a0→"}
                                            </span>
                                        </strong>
                                        <span>
                                            Plandan sapmanın güncel taban fiyat
                                            ve toleransla saatlik tutarını
                                            hesaplayın.
                                        </span>
                                    </a>
                                    <a
                                        className={styles.crossLinkCard}
                                        href={marketPages.outageCalculator.path}
                                    >
                                        <strong>
                                            Arıza{" "}
                                            <span className={styles.nowrap}>
                                                {"simülatörü\u00a0→"}
                                            </span>
                                        </strong>
                                        <span>
                                            Köşk veya inverter devre dışı
                                            kalınca kalan kapasite ve DBP
                                            süresini görün.
                                        </span>
                                    </a>
                                </div>
                            </section>
                        </article>
                    </div>

                    <section
                        className={styles.ctaBand}
                        aria-labelledby="forecast-file-cta-heading"
                    >
                        <h2 id="forecast-file-cta-heading">
                            Kendi santralinizin yarınki tahminini şablonunuzda
                            deneyin
                        </h2>
                        <p>
                            Pyracast, santralinizin yarınki saatlik veya 15
                            dakikalık güneş üretim tahminini her sabah hazırlar;
                            tek tıkla 24 saatlik sütunu kopyalayın veya Excel
                            dosyasını e-postanızdan açın.
                        </p>
                        <div className={styles.ctaLinks}>
                            <a
                                className={styles.ctaPrimary}
                                href={signUpPath("tr")}
                            >
                                Kendi santralimin tahminini dene
                            </a>
                            <a
                                className={styles.ctaSecondary}
                                href={publicPath("tr", "home")}
                            >
                                Nasıl çalışır?
                            </a>
                        </div>
                    </section>
                </main>
            </SiteShell>
        </>
    );
}
