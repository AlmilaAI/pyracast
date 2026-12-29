import { guidePath, kupstPath } from "@/lib/content/paths";
import { publicPath, marketPages } from "@/lib/public-metadata";
import {
    selfConsumptionSources,
    selfConsumptionStructuredGraph,
    selfConsumptionUpdated,
} from "@/lib/self-consumption-metadata";
import { signUpPath } from "@/lib/sign-up-path";
import { SelfConsumptionStage } from "./instruments/self-consumption/stage";
import styles from "./instruments/self-consumption/page.module.css";
import { SiteShell } from "./site-shell";
import { StructuredData } from "./structured-data";

const unlicensed2027Path = `${guidePath("ges-2027-degisiklikleri")}#lisanssiz-santraller`;
const outagePath = marketPages.outageCalculator.path;

const tocItems = [
    { id: "oz-tuketim-araci", title: "Yük kaydırma simülatörü" },
    { id: "ornek-hesap", title: "Örnek hesap (400 kWh vs 0 kWh)" },
    {
        id: "sinirlar-ve-varsayimlar",
        title: "Sınırlar, birimler ve varsayımlar",
    },
    { id: "ilgili-rehberler", title: "İlgili rehberler ve araçlar" },
];

export function SelfConsumptionPage() {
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
            <StructuredData data={selfConsumptionStructuredGraph()} />
            <SiteShell
                language="tr"
                page="selfConsumptionCalculator"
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
                    <nav className={styles.topBar} aria-label="Sayfa menüsü">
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

                    <div className={styles.hero}>
                        <header>
                            <h1>
                                Güneş varken hangi yükü{" "}
                                <em>çalıştırmalıyım?</em>
                            </h1>
                            <div className={styles.metaRow}>
                                <span>
                                    Güncelleme:{" "}
                                    <time dateTime={selfConsumptionUpdated}>
                                        29 Aralık 2026
                                    </time>
                                </span>
                                <span>
                                    Yalnızca kWh enerji dengesi · Aynı sayaçtaki
                                    lisanssız GES, fabrika ve sulama tesisleri
                                </span>
                            </div>
                            <p>
                                Pompa, kompresör, soğutma grubu veya parti
                                hattını yarının güneş penceresine çektiğinizde
                                şebekeden çekilen ek enerjinin (kWh) ne kadar
                                düştüğünü ve olası bulut geçişinde seçtiğiniz
                                saatin dayanıp dayanmadığını örnek 600 kW AC
                                eğrisi üzerinde görün.
                            </p>
                            <p
                                className={styles.meterScope}
                                data-testid="meter-scope-note"
                            >
                                <strong>Kapsam:</strong> Bu hesap, güneş
                                üretimiyle yüklerin aynı çift yönlü sayacın
                                arkasında bulunduğu tesisler içindir. Farklı
                                sayaçlar arasındaki mahsuplaşmayı hesaplamaz.
                            </p>
                        </header>
                    </div>

                    <SelfConsumptionStage />

                    <div className={styles.articleLayout}>
                        <nav aria-label="İçindekiler" className={styles.toc}>
                            <strong>İçindekiler</strong>
                            <ol>
                                {tocItems.map(({ id, title }) => (
                                    <li key={id}>
                                        <a href={`#${id}`}>{title}</a>
                                    </li>
                                ))}
                            </ol>
                        </nav>

                        <article className={styles.articleBody}>
                            <section id="ornek-hesap">
                                <h2>
                                    Örnek hesap: 300 kW taban yükü + 200 kW × 2
                                    saat pompa
                                </h2>
                                <p>
                                    Aynı <strong>400 kWh</strong> elektrik
                                    tüketimini yapan 200 kW&apos;lık bir sulama
                                    veya proses pompasının sabah ile öğle
                                    saatleri arasındaki farkı saatlik brüt AC
                                    üretim (
                                    <code>
                                        G<sub>t</sub>
                                    </code>
                                    ), sabit taban yükü (
                                    <code>
                                        B<sub>t</sub>
                                    </code>
                                    ) ve kaydırılabilir yük (
                                    <code>
                                        L<sub>t</sub>
                                    </code>
                                    ) dengesinden doğrudan hesaplanır:
                                </p>
                                <div className={styles.formulaBox}>
                                    <span>
                                        Şebeke çekişi:{" "}
                                        <strong>
                                            E<sub>şebeke</sub> = Σ max(0, B
                                            <sub>t</sub> + L<sub>t</sub> − G
                                            <sub>t</sub>) · Δt
                                        </strong>
                                    </span>
                                    <span>
                                        Güneş öz tüketimi:{" "}
                                        <strong>
                                            E<sub>öz</sub> = Σ min(G<sub>t</sub>
                                            , B<sub>t</sub> + L<sub>t</sub>) ·
                                            Δt
                                        </strong>
                                    </span>
                                </div>
                                <table
                                    className={styles.exampleTable}
                                    data-testid="worked-example-table"
                                >
                                    <caption>
                                        300 kW sabit taban yükü üzerinde 200 kW
                                        × 2 saat pompa karşılaştırması
                                    </caption>
                                    <thead>
                                        <tr>
                                            <th scope="col">Pencere</th>
                                            <th scope="col">
                                                Güneş (G<sub>t</sub>)
                                            </th>
                                            <th scope="col">Toplam yük</th>
                                            <th scope="col">
                                                Ek şebeke çekişi
                                            </th>
                                        </tr>
                                    </thead>
                                    <tbody>
                                        <tr data-testid="example-row-morning">
                                            <th scope="row">08:00–10:00</th>
                                            <td>200, 300 kW</td>
                                            <td>500, 500 kW</td>
                                            <td>
                                                <strong>400 kWh</strong> (500 −
                                                100 kWh taban çekişi)
                                            </td>
                                        </tr>
                                        <tr data-testid="example-row-midday">
                                            <th scope="row">12:00–14:00</th>
                                            <td>550, 600 kW</td>
                                            <td>500, 500 kW</td>
                                            <td>
                                                <strong>0 kWh</strong> (her iki
                                                saatte güneş yeterli)
                                            </td>
                                        </tr>
                                    </tbody>
                                </table>
                                <p>
                                    08:00–10:00 arasında 300 kW taban yükü tek
                                    başına zaten 08:00 saatinde 100 kWh şebeke
                                    çekişi oluşturur; 200 kW pompa eklendiğinde
                                    çekiş 500 kWh&apos;e çıkar ve pompanın
                                    oluşturduğu{" "}
                                    <strong>ek şebeke çekişi</strong> 400 kWh
                                    olur. Pompa 12:00–14:00 aralığına
                                    alındığında 550 kW ve 600 kW güneş üretimi
                                    toplam 500 kW yükü tamamen karşılar; ek
                                    şebeke çekişi <strong>0 kWh</strong>&apos;e
                                    iner.
                                </p>
                            </section>

                            <section id="sinirlar-ve-varsayimlar">
                                <h2>Sınırlar, birimler ve varsayımlar</h2>
                                <ul>
                                    <li>
                                        <strong>
                                            Aynı fiziksel sayaç sınırı:
                                        </strong>{" "}
                                        Bu hesap, güneş üretimiyle yüklerin aynı
                                        çift yönlü sayacın arkasında bulunduğu
                                        tesisler içindir; farklı bağlantı
                                        noktalarındaki sayaçlar arasında yapılan
                                        mahsuplaşmayı hesaplamaz.
                                    </li>
                                    <li>
                                        <strong>
                                            Yalnızca kWh, otomatik TL tasarrufu
                                            değil:
                                        </strong>{" "}
                                        Kaçınılan her kWh şebeke çekişi otomatik
                                        olarak TL fatura tasarrufuna eşit
                                        değildir. Satışa verilmekten vazgeçilen
                                        fazla enerji geliri, dağıtım bedelleri,
                                        saatlik mahsuplaşma sınırları ve tesis
                                        sözleşmeniz TL etkisini ayrı belirler.
                                    </li>
                                    <li>
                                        <strong>
                                            Brüt AC üretim ile net ihraç farkı:
                                        </strong>{" "}
                                        Eğrideki{" "}
                                        <code>
                                            G<sub>t</sub>
                                        </code>{" "}
                                        değeri santralin brüt AC üretimidir;
                                        şebekeye verilen net satış (ihraç)
                                        miktarı değildir.
                                    </li>
                                    <li>
                                        <strong>
                                            Taban yükünde çift sayım uyarısı:
                                        </strong>{" "}
                                        Kaydırılabilir pompa veya makine gücünü{" "}
                                        <code>
                                            B<sub>t</sub>
                                        </code>{" "}
                                        taban yükünün içine ayrıca dâhil
                                        etmeyin; aksi hâlde aynı yük iki kez
                                        sayılır.
                                    </li>
                                    <li>
                                        <strong>
                                            Depolama ve kojenerasyon hariç (v1):
                                        </strong>{" "}
                                        Bu ilk sürüm batarya depolama (BESS) ve
                                        kojenerasyon ya da yedek jeneratör
                                        bulunan tesisleri kapsamaz.
                                    </li>
                                    <li>
                                        <strong>
                                            Eksik saatler 0 sayılmaz:
                                        </strong>{" "}
                                        Ölçüm veya tahmin dizisinde eksik kalan
                                        saatlik aralıklar <code>0</code> kabul
                                        edilmez; <code>—</code> olarak korunur.
                                    </li>
                                    <li>
                                        <strong>
                                            Saatlik ortalama sınırı:
                                        </strong>{" "}
                                        Saatlik ortalamalar saat içi bulut
                                        geçişlerini ve kısa süreli motor
                                        kalkış/pik çekişlerini düzleştirir; aynı
                                        saat içinde hem kısa süreli şebeke
                                        çekişi hem şebekeye veriş yaşanabilir.
                                    </li>
                                    <li>
                                        <strong>
                                            Sentetik bulut stres testi (−%20):
                                        </strong>{" "}
                                        &ldquo;Bulut geçerse (−%20)?&rdquo;
                                        düğmesi gerçek hava tahmini değil,
                                        seçili yük penceresinin üretim düşüşüne
                                        ne kadar pay bıraktığını gösteren
                                        sentetik bir stres testidir.
                                    </li>
                                </ul>

                                <h3>Dayanaklar</h3>
                                <ol>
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
                            </section>

                            <section id="ilgili-rehberler">
                                <h2>İlgili rehberler ve araçlar</h2>
                                <p>
                                    Lisanssız santral kuralları, arıza bildirimi
                                    ve sapma hesapları için ilgili sayfalara
                                    geçin:
                                </p>
                                <ul className={styles.relatedGrid}>
                                    <li>
                                        <a href={unlicensed2027Path}>
                                            <strong>
                                                Lisanssız GES 2027 takvimi →
                                            </strong>
                                            <span>
                                                Tüketim birleştirme, SCADA
                                                takvimi ve 10 yıl sonrası
                                                kurallar.
                                            </span>
                                        </a>
                                    </li>
                                    <li>
                                        <a href={outagePath}>
                                            <strong>
                                                Arıza etkisi simülatörü →
                                            </strong>
                                            <span>
                                                Köşk veya inverter devreden
                                                çıkınca kalan kapasiteyi ve
                                                bildirim akışını görün.
                                            </span>
                                        </a>
                                    </li>
                                    <li>
                                        <a href={kupstPath}>
                                            <strong>KÜPST hesaplayıcı →</strong>
                                            <span>
                                                Lisanslı santraller için saatlik
                                                sapma ve taban fiyat tutarı.
                                            </span>
                                        </a>
                                    </li>
                                </ul>
                            </section>
                        </article>
                    </div>

                    <section
                        className={styles.signupBanner}
                        aria-labelledby="self-consumption-cta-heading"
                    >
                        <h2 id="self-consumption-cta-heading">
                            Sentetik eğri yerine kendi santralinizin tahminiyle
                            planlayın
                        </h2>
                        <p>
                            Pyracast, santralinizin kurulu gücü ve geçmiş üretim
                            verisiyle yarının saatlik güneş üretim tahminini
                            hazırlar; hangi yükü hangi pencerede
                            çalıştıracağınızı gerçek hava tahminine göre
                            belirlersiniz.
                        </p>
                        <div className={styles.signupActions}>
                            <a
                                className={styles.signupPrimary}
                                href={signUpPath("tr")}
                            >
                                Yarınki üretimi kendi santraliniz için görün
                            </a>
                            <a
                                className={styles.signupSecondary}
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
