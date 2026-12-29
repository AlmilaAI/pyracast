import { requestBundle } from "@/lib/content/request";
import { plantDay } from "@/lib/format/time";
import { guidePath, instrumentSlugs, kupstPath } from "@/lib/content/paths";
import {
    outageRippleSources,
    outageRippleStructuredGraph,
    outageRippleUpdated,
} from "@/lib/outage-ripple-metadata";
import { marketPages } from "@/lib/public-metadata";
import { CalculatorPage } from "./calculator-page";
import { deliveryGates } from "./instruments/gates";
import { OutageRippleStage } from "./instruments/outage-ripple/stage";

const aggregatorGuidePath = guidePath("toplayiciyla-calisan-ges");
const kgupGuidePath = guidePath(instrumentSlugs["kgup-instrument"]);

const tocItems = [
    { id: "ariza-etkisi", title: "Arıza etkisi ve bildirim akışı" },
    { id: "dbp-ve-kapilar", title: "DBP 1 saat kuralı ve piyasa kapıları" },
    { id: "ilgili-rehberler", title: "İlgili rehberler ve araçlar" },
] as const;

const relatedLinks = [
    {
        href: aggregatorGuidePath,
        title: "Toplayıcıyla çalışan GES rehberi",
        description:
            "Sözleşme kontrol listesi, toplu KÜPST ve DBP ceza sorumluluğu.",
    },
    {
        href: kgupGuidePath,
        title: "KGÜP ve piyasa saatleri",
        description:
            "Şu anda hangi saatlerin satış ve plan kapılarının açık olduğunu görün.",
    },
    {
        href: kupstPath,
        title: "KÜPST hesaplayıcı",
        description:
            "Plandan sapmanın 750 TL taban fiyat ve toleransla saatlik tutarını hesaplayın.",
    },
] as const;

export function OutageRipplePage() {
    const gates = deliveryGates(
        requestBundle().ruleData.rules,
        plantDay("Europe/Istanbul"),
    );
    return (
        <CalculatorPage
            page="outageCalculator"
            currentPath={marketPages.outageCalculator.path}
            structuredData={outageRippleStructuredGraph()}
            toc={tocItems}
            title="Arıza etkisi ve"
            titleAccent="bildirim akışı."
            meta={
                <>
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
                </>
            }
            lead={
                <p>
                    Sahada köşk veya inverter devre dışı kaldığında ticaret
                    masasının hangi saatlerde satış (GİP) ve plan (KGÜP)
                    güncelleyebileceğini,{" "}
                    <strong>1 Ocak 2027&apos;den itibaren</strong> geçerli 1
                    saatlik DBP bildirim sınırını ve ekibe iletilecek hazır
                    özeti örnek bir 40 MW sentetik santral üzerinde görün.
                </p>
            }
            instrument={
                gates ? (
                    <OutageRippleStage gates={gates} />
                ) : (
                    <p role="status">Bu günün piyasa saatleri bilinmiyor.</p>
                )
            }
            sections={
                <section id="dbp-ve-kapilar">
                    <h2>DBP 1 saat kuralı ve piyasa kapıları</h2>
                    <p>
                        Sahada arızayı gören işletme mühendisi ile EPİAŞ ve
                        TEİAŞ bildirimlerini yapan ticaret masası ya da
                        toplayıcı çoğu zaman farklı kişilerdir. Dört kural
                        dakikalık sırayı belirler:
                    </p>
                    <ul>
                        <li>
                            <strong>Toplayıcıya derhâl bildirim:</strong>{" "}
                            Toplayıcı altında çalışan piyasa katılımcısı
                            santraller her kapasite kaybını portföy bildirimi
                            için toplayıcıya derhâl iletir (Şeffaflık
                            Yönetmeliği madde 7/6).
                        </li>
                        <li>
                            <strong>
                                DBP 1 saat sınırı (1 Ocak 2027&apos;den
                                itibaren):
                            </strong>{" "}
                            Emre amade güçte tesis için <strong>30 MW</strong>,
                            toplayıcı portföyü için <strong>50 MW</strong> ve
                            üzeri değişimler olaydan itibaren en geç{" "}
                            <strong>1 saat içinde</strong> DBP web formundan
                            açıklanır; gece ve tatil günleri de buna dâhildir.
                            Eşik altında kalsa bile fiyatı önemli ölçüde
                            etkileyebilecek dâhilî bilgi açıklanır ve
                            açıklanmadan önce işlem yapılamaz.
                        </li>
                        {gates && (
                            <li>
                                <strong>
                                    {`Satış (GİP) H−${gates.intradayGate}, Plan (KGÜP) H−${gates.planGate}:`}
                                </strong>{" "}
                                Teslim saatine {gates.intradayGate} dakika kala
                                gün içi piyasası kapanır; fazla satıştan doğan
                                dengesizlik yalnız bu sınırdan önce alınan geri
                                alımlarla düşer. Plan güncellemesi{" "}
                                {gates.planGate} dakika kalana kadar açıktır
                                ancak TEİAŞ talimatı veya kısıt listesi
                                KGÜP&apos;ü daha erken kilitleyebilir (DUY madde
                                69/1, 71/3).
                            </li>
                        )}
                        <li>
                            <strong>Yarının planı:</strong> Arıza ertesi güne
                            sarkıyorsa gün öncesi tekliflerini, EAK ve KGÜP
                            değerlerini güncelleyin.
                        </li>
                    </ul>

                    <h3>Dayanaklar</h3>
                    <ol>
                        {outageRippleSources.map(({ title, url }) => (
                            <li key={url}>
                                <a href={url} rel="noopener noreferrer">
                                    {title}
                                </a>
                            </li>
                        ))}
                    </ol>
                </section>
            }
            related={{
                id: "ilgili-rehberler",
                title: "İlgili rehberler ve araçlar",
                intro: "Arıza sonrası sorumluluk paylaşımı, saatlik kapılar ve sapma maliyetini ayrıntılı incelemek için ilgili rehberlere geçin:",
                items: relatedLinks,
            }}
        />
    );
}
