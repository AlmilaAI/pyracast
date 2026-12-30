import { guidePath, instrumentSlugs, kupstPath } from "@/lib/content/paths";
import { requestBundle } from "@/lib/content/request";
import { formatDay, plantDay } from "@/lib/format/time";
import {
    outageRippleSources,
    outageRippleStructuredGraph,
    outageRippleUpdated,
} from "@/lib/outage-ripple-metadata";
import { marketPages } from "@/lib/public-metadata";
import { CalculatorPage } from "./calculator-page";
import { clock } from "./instruments/gates";
import { datedOutageRules } from "./instruments/outage-ripple/model";
import { OutageRippleStage } from "./instruments/outage-ripple/stage";
import marketStyles from "./market-page.module.css";

const aggregatorGuidePath = guidePath("toplayiciyla-calisan-ges");
const kgupGuidePath = guidePath(instrumentSlugs["kgup-instrument"]);
const imbalanceGuidePath = guidePath(instrumentSlugs["imbalance-instrument"]);

const tocItems = [
    { id: "ariza-etkisi", title: "Arıza bildirimi ve saatler" },
    { id: "dbp-ve-kapilar", title: "Bildirim kuralları" },
    { id: "ilgili-rehberler", title: "İlgili rehberler ve araçlar" },
] as const;

const relatedLinks = [
    {
        href: imbalanceGuidePath,
        title: "Enerji dengesizliği hesaplayıcısı",
        description:
            "Düzeltilemeyen saatin dengesizlik ve KÜPST tutarını birlikte görün.",
    },
    {
        href: kgupGuidePath,
        title: "KGÜP ve piyasa saatleri",
        description: "Şu anda hangi saatin satışı ve planı açık, görün.",
    },
    {
        href: aggregatorGuidePath,
        title: "Toplayıcıyla çalışan GES rehberi",
        description:
            "Sözleşme kontrol listesi, toplu KÜPST ve DBP ceza sorumluluğu.",
    },
    {
        href: kupstPath,
        title: "Plandan sapma bedeli (KÜPST) hesaplayıcı",
        description:
            "Plandan sapmanın 750 TL taban fiyat ve toleransla saatlik tutarı.",
    },
] as const;

export async function OutageRipplePage() {
    const now = new Date();
    const today = plantDay("Europe/Istanbul", 0, now);
    const served = Math.floor(now.getTime() / 60_000);
    const dated = datedOutageRules(
        (await requestBundle()).ruleData.rules,
        today,
    );
    const rules = dated[0] ?? null;
    return (
        <CalculatorPage
            page="outageCalculator"
            currentPath={marketPages.outageCalculator.path}
            structuredData={outageRippleStructuredGraph()}
            toc={tocItems}
            title="Arıza oldu."
            titleAccent="Kime, kaça kadar?"
            meta={
                <span>
                    Güncellendi:{" "}
                    <time dateTime={outageRippleUpdated}>30 Aralık 2026</time>
                </span>
            }
            instrument={
                rules ? (
                    <OutageRippleStage dated={dated} served={served} />
                ) : (
                    <p role="status">Bu günün piyasa saatleri bilinmiyor.</p>
                )
            }
            sections={
                <section id="dbp-ve-kapilar">
                    <h2>Bildirim kuralları</h2>
                    <ul>
                        <li>
                            <strong>Kime bildirilir:</strong> Toplayıcıyla
                            çalışıyorsanız her kaybı toplayıcıya hemen iletin.
                            Santral iletime bağlıysa, satışı kim yaparsa yapsın,
                            zorunlu kaybı TEİAŞ&apos;a da bildirin.
                        </li>
                        <li>
                            <strong>Lisanssız santral:</strong> Dağıtıma
                            bağlıysanız ilk on yılda satışı görevli tedarik
                            şirketi yapar ve KGÜP/EAK&apos;yi toplu bildirir;
                            arızayı ona iletin. On yıl sonrası uygun tesisler
                            toplayıcıyla çalışabilir (OSB mülkiyetindeki
                            lisanssız tesisler hariç). İletime bağlıysanız
                            zorunlu kaybı TEİAŞ&apos;a bildirir, üretim planını
                            (KGÜP) ve kullanılabilir gücü (EAK) de siz
                            verirsiniz.
                        </li>
                        <li>
                            <strong>DBP 1 saat:</strong> Tesiste{" "}
                            {rules ? `${rules.dbpPlantMw} MW` : "30 MW"},
                            portföyde{" "}
                            {rules ? `${rules.dbpPortfolioMw} MW` : "50 MW"} ve
                            üzeri kayıplar ile fiyatı etkileyebilecek olaylar 1
                            saat içinde DBP web formundan açıklanır; gece ve
                            tatil dâhildir
                            {rules && !rules.dbpInForce
                                ? ` (yürürlük: ${formatDay("tr", rules.dbpStartDay)}).`
                                : "."}{" "}
                            Yenilenebilir enerji kaynak garantisi (YEK-G)
                            kapsamındaki tesiste MW eşiği aranmaz. Açıklamadan
                            önce işlem yapılmaz; eksik üretim için elektrik
                            almak da buna dâhildir.
                        </li>
                        {rules && (
                            <li>
                                <strong>
                                    Gün içi piyasa (GİP) ve üretim planı (KGÜP):
                                </strong>{" "}
                                Satış teslimden {rules.intradayGate} dk, plan{" "}
                                {rules.planGate} dk önce kapanır. TEİAŞ talimatı
                                veya kısıt listesi planı daha erken
                                kilitleyebilir.
                            </li>
                        )}
                        {rules && (
                            <li>
                                <strong>Yarının planı:</strong> Arıza yarına
                                sarkıyorsa yarının teklifini (son{" "}
                                {clock(rules.offersMin)}), EAK ve KGÜP&apos;ünü
                                (son {clock(rules.planMin)}) kalan güce göre
                                güncelleyin.
                            </li>
                        )}
                    </ul>

                    <details className={marketStyles.sources}>
                        <summary>Dayanak</summary>
                        {outageRippleSources.map(({ title, url }) => (
                            <a
                                key={url}
                                className={marketStyles.source}
                                href={url}
                                rel="noopener noreferrer"
                            >
                                {title}
                            </a>
                        ))}
                    </details>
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
