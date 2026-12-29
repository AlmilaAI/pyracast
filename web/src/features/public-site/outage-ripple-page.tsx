import { requestBundle } from "@/lib/content/request";
import { plantDay } from "@/lib/format/time";
import { deliveryGates } from "./instruments/gates";
import { guidePath, instrumentSlugs, kupstPath } from "@/lib/content/paths";
import {
    outageRippleSources,
    outageRippleStructuredGraph,
    outageRippleUpdated,
} from "@/lib/outage-ripple-metadata";
import { publicPath } from "@/lib/public-metadata";
import { signUpPath } from "@/lib/sign-up-path";
import { OutageRippleStage } from "./instruments/outage-ripple/stage";
import styles from "./instruments/outage-ripple/page.module.css";
import { SiteShell } from "./site-shell";
import { StructuredData } from "./structured-data";

const aggregatorGuidePath = guidePath("toplayiciyla-calisan-ges");
const kgupGuidePath = guidePath(instrumentSlugs["kgup-instrument"]);

const tocItems = [
    { id: "ariza-etkisi", title: "Arıza etkisi ve bildirim akışı" },
    { id: "dbp-ve-kapilar", title: "DBP 1 saat kuralı ve piyasa kapıları" },
    { id: "ilgili-rehberler", title: "İlgili rehberler ve araçlar" },
];

export function OutageRipplePage() {
    const gates = deliveryGates(
        requestBundle().ruleData.rules,
        plantDay("Europe/Istanbul"),
    );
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
            <StructuredData data={outageRippleStructuredGraph()} />
            <SiteShell
                language="tr"
                page="outageCalculator"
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
                                Arıza etkisi ve <em>bildirim akışı.</em>
                            </h1>
                            <div className={styles.date}>
                                <span>
                                    Güncelleme:{" "}
                                    <time dateTime={outageRippleUpdated}>
                                        29 Aralık 2026
                                    </time>
                                </span>
                                <span>
                                    {gates &&
                                        `GİP H−${gates.intradayGate} · KGÜP H−${gates.planGate} · `}
                                    DBP 1 saat (1 Ocak 2027)
                                </span>
                            </div>
                            <p>
                                Sahada köşk veya inverter devre dışı kaldığında
                                ticaret masasının hangi saatlerde satış (GİP) ve
                                plan (KGÜP) güncelleyebileceğini,{" "}
                                <strong>1 Ocak 2027&apos;den itibaren</strong>{" "}
                                geçerli 1 saatlik DBP bildirim sınırını ve ekibe
                                iletilecek hazır özeti örnek bir 40 MW sentetik
                                santral üzerinde görün.
                            </p>
                        </header>
                    </div>

                    {gates ? (
                        <OutageRippleStage gates={gates} />
                    ) : (
                        <p role="status">
                            Bu günün piyasa saatleri bilinmiyor.
                        </p>
                    )}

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
                            <section id="dbp-ve-kapilar">
                                <h2>DBP 1 saat kuralı ve piyasa kapıları</h2>
                                <p>
                                    Sahada arızayı gören işletme mühendisi ile
                                    EPİAŞ ve TEİAŞ bildirimlerini yapan ticaret
                                    masası ya da toplayıcı çoğu zaman farklı
                                    kişilerdir. Dört kural dakikalık sırayı
                                    belirler:
                                </p>
                                <ul>
                                    <li>
                                        <strong>
                                            Toplayıcıya derhâl bildirim:
                                        </strong>{" "}
                                        Toplayıcı altında çalışan piyasa
                                        katılımcısı santraller her kapasite
                                        kaybını portföy bildirimi için
                                        toplayıcıya derhâl iletir (Şeffaflık
                                        Yönetmeliği madde 7/6).
                                    </li>
                                    <li>
                                        <strong>
                                            DBP 1 saat sınırı (1 Ocak
                                            2027&apos;den itibaren):
                                        </strong>{" "}
                                        Emre amade güçte tesis için{" "}
                                        <strong>30 MW</strong>, toplayıcı
                                        portföyü için <strong>50 MW</strong> ve
                                        üzeri değişimler olaydan itibaren en geç{" "}
                                        <strong>1 saat içinde</strong> DBP web
                                        formundan açıklanır; gece ve tatil
                                        günleri de buna dâhildir. Eşik altında
                                        kalsa bile fiyatı önemli ölçüde
                                        etkileyebilecek dâhilî bilgi açıklanır
                                        ve açıklanmadan önce işlem yapılamaz.
                                    </li>
                                    {gates && (
                                        <li>
                                            <strong>
                                                {`Satış (GİP) H−${gates.intradayGate}, Plan (KGÜP) H−${gates.planGate}:`}
                                            </strong>{" "}
                                            Teslim saatine {gates.intradayGate}{" "}
                                            dakika kala gün içi piyasası
                                            kapanır; fazla satıştan doğan
                                            dengesizlik yalnız bu sınırdan önce
                                            alınan geri alımlarla düşer. Plan
                                            güncellemesi {gates.planGate} dakika
                                            kalana kadar açıktır ancak TEİAŞ
                                            talimatı veya kısıt listesi
                                            KGÜP&apos;ü daha erken
                                            kilitleyebilir (DUY madde 69/1,
                                            71/3).
                                        </li>
                                    )}
                                    <li>
                                        <strong>Yarının planı:</strong> Arıza
                                        ertesi güne sarkıyorsa gün öncesi
                                        tekliflerini, EAK ve KGÜP değerlerini
                                        güncelleyin.
                                    </li>
                                </ul>

                                <h3>Dayanaklar</h3>
                                <ol>
                                    {outageRippleSources.map(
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
                                    Arıza sonrası sorumluluk paylaşımı, saatlik
                                    kapılar ve sapma maliyetini ayrıntılı
                                    incelemek için ilgili rehberlere geçin:
                                </p>
                                <div className={styles.crossLinks}>
                                    <a
                                        className={styles.crossLinkCard}
                                        href={aggregatorGuidePath}
                                    >
                                        <strong>
                                            Toplayıcıyla çalışan GES rehberi →
                                        </strong>
                                        <span>
                                            Sözleşme kontrol listesi, toplu
                                            KÜPST ve DBP ceza sorumluluğu.
                                        </span>
                                    </a>
                                    <a
                                        className={styles.crossLinkCard}
                                        href={kgupGuidePath}
                                    >
                                        <strong>
                                            KGÜP ve piyasa saatleri →
                                        </strong>
                                        <span>
                                            Şu anda hangi saatlerin satış ve
                                            plan kapılarının açık olduğunu
                                            görün.
                                        </span>
                                    </a>
                                    <a
                                        className={styles.crossLinkCard}
                                        href={kupstPath}
                                    >
                                        <strong>KÜPST hesaplayıcı →</strong>
                                        <span>
                                            Plandan sapmanın 750 TL taban fiyat
                                            ve toleransla saatlik tutarını
                                            hesaplayın.
                                        </span>
                                    </a>
                                </div>
                            </section>
                        </article>
                    </div>

                    <section
                        className={styles.ctaBand}
                        aria-labelledby="outage-cta-heading"
                    >
                        <h2 id="outage-cta-heading">
                            Kendi santralinizin saatlik üretim tahminini ve
                            arıza etkisini takip edin
                        </h2>
                        <p>
                            Pyracast, yarının saatlik veya 15 dakikalık güneş
                            üretim tahminini hazırlar; devre dışı kalan köşk
                            veya ünitelerin kalan kapasiteye etkisini doğrudan
                            kendi santralinizin eğrisi üzerinde gösterir.
                        </p>
                        <div className={styles.ctaLinks}>
                            <a
                                className={styles.ctaPrimary}
                                href={signUpPath("tr")}
                            >
                                Ücretsiz deneyin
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
