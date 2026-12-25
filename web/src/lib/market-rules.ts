// The figures of market law that pages and calculators may state, each read from its primary text.
// A changed figure is a new version beside the old one: a past day keeps the rule it was settled by.

type Source = {
    title: string;
    url: string;
    readOn: string;
};

type Citation = {
    source: Source;
    article: string;
};

export type MarketRule = {
    market: "TR";
    value: number;
    unit: "TL/MWh" | "ratio" | "count" | "minutes";
    appliesTo: string;
    validFrom: string;
    validUntil?: string;
    source: Source;
    article: string;
    also?: readonly Citation[];
};

const gazette = "https://www.resmigazete.gov.tr/eskiler";
const readOn = "2026-12-25";
const epiasReadOn = "2026-12-26";

const amendmentMarch2015: Source = {
    title: "Dengeleme ve Uzlaştırma Yönetmeliği değişikliği (Resmî Gazete 28.03.2015, 29309)",
    url: `${gazette}/2015/03/20150328-7.htm`,
    readOn: epiasReadOn,
};
const epiasIntradayGate: Source = {
    title: "EPİAŞ Gün İçi Piyasası duyurusu (1 Ekim 2018)",
    url: "https://www.epias.com.tr/tum-duyurular/piyasa-duyurulari/elektrik/gip/gun-ici-piyasasinda-fiziki-teslimattan-once-islem-yapilma-suresi-1-ekim-2018-pazartesi-gunu-saat-1500-itibariyle-60-dakikaya-dusurulecektir/",
    readOn: epiasReadOn,
};

const amendment2024: Source = {
    title: "Dengeleme ve Uzlaştırma Yönetmeliği değişikliği (Resmî Gazete 17.12.2024, 32755)",
    url: `${gazette}/2024/12/20241217-22.htm`,
    readOn,
};
const amendment2025: Source = {
    title: "Dengeleme ve Uzlaştırma Yönetmeliği değişikliği (Resmî Gazete 21.01.2025, 32789)",
    url: `${gazette}/2025/01/20250121-3.htm`,
    readOn,
};
const amendmentOctober2026: Source = {
    title: "Dengeleme ve Uzlaştırma Yönetmeliği değişikliği (Resmî Gazete 19.10.2026, 33405)",
    url: `${gazette}/2026/10/20261019-2.pdf`,
    readOn,
};
const amendmentDecember2026: Source = {
    title: "Dengeleme ve Uzlaştırma Yönetmeliği değişikliği (Resmî Gazete 05.12.2026, 33451)",
    url: `${gazette}/2026/12/20261205-10.htm`,
    readOn,
};
export const deviationDecision: Source = {
    title: "14907 sayılı Kurul Kararı (Resmî Gazete 19.10.2026, 33405)",
    url: `${gazette}/2026/10/20261019-9.pdf`,
    readOn,
};

// Article 7: in force from the billing period after the day of publication, 19 October 2026.
const decided = {
    market: "TR",
    unit: "ratio",
    validFrom: "2026-11-01",
    source: deviationDecision,
} as const;

const consumption = { ...decided, validFrom: "2027-01-01" } as const;

const registered = {
    "kupst.priceFloor": [
        {
            market: "TR",
            value: 750,
            unit: "TL/MWh",
            appliesTo: "KÜPST hesaplanan bütün birimler",
            validFrom: "2025-01-01",
            validUntil: "2026-12-31",
            source: amendment2024,
            article: "madde 23 (Yönetmelik 110/3, formül 17a)",
        },
        {
            market: "TR",
            value: 750,
            unit: "TL/MWh",
            appliesTo: "KÜPST hesaplanan bütün birimler",
            validFrom: "2027-01-01",
            source: amendment2025,
            article: "madde 13 (Yönetmelik 110/3, formül 17a)",
        },
    ],
    "kupst.tolerance.licensed": [
        {
            ...decided,
            value: 0.08,
            appliesTo: "Güneş",
            article: "madde 3/1 (b)",
        },
    ],
    "kupst.tolerance.storage": [
        {
            ...decided,
            value: 0.05,
            appliesTo: "Depolamalı elektrik üretim tesisleri",
            article: "madde 3/1 (c)",
        },
    ],
    "kupst.tolerance.unlicensedTransmission": [
        {
            ...decided,
            value: 0.2,
            appliesTo: "İletim sisteminden bağlı lisanssız santraller",
            article: "madde 3/1 (d)",
        },
    ],
    "kupst.tolerance.unlicensedDistribution": [
        {
            ...decided,
            value: 0.25,
            appliesTo: "Dağıtım sisteminden bağlı lisanssız santraller",
            article: "madde 3/1 (e)",
        },
    ],
    "kupst.tolerance.consumptionOfCategories": [
        {
            ...consumption,
            value: 0.75,
            appliesTo:
                "Yönetmeliğin 17/2 (a), (b), (c) ve (ç) bentleri kapsamındaki çekiş birimleri",
            article: "madde 3/1 (g), geçici madde 1",
        },
    ],
    "kupst.tolerance.otherConsumption": [
        {
            ...consumption,
            value: 0.3,
            appliesTo: "Diğer tüketimlere ilişkin çekiş birimleri",
            article: "madde 3/1 (ğ), geçici madde 1",
        },
    ],
    "kupst.coefficient.licensed": [
        {
            ...decided,
            value: 0.05,
            appliesTo:
                "Yenilenebilir kaynaklı diğer üretim tesisleri, arıza adedi sınırın altında",
            article: "madde 2/1 (f)",
        },
    ],
    "kupst.coefficient.licensedManyFaults": [
        {
            ...decided,
            value: 0.08,
            appliesTo:
                "Yenilenebilir kaynaklı diğer üretim tesisleri, arıza adedi sınırda veya üstünde",
            article: "madde 2/1 (f)",
        },
    ],
    "kupst.manyFaults": [
        {
            ...decided,
            value: 30,
            unit: "count",
            appliesTo:
                "Yenilenebilir kaynaklı birim için bir fatura döneminde girilen arıza adedi",
            article: "madde 2/1 (f)",
        },
    ],
    "kupst.coefficient.storage": [
        {
            ...decided,
            value: 0.1,
            appliesTo: "Depolamalı elektrik üretim tesisleri",
            article: "madde 2/1 (a)",
        },
    ],
    "kupst.coefficient.unlicensedTransmission": [
        {
            ...decided,
            value: 0.02,
            appliesTo:
                "İletim sisteminden bağlı lisanssız santraller, santral bazlı",
            article: "madde 2/1 (c)",
        },
    ],
    "kupst.coefficient.unlicensedDistribution": [
        {
            ...decided,
            value: 0.01,
            appliesTo:
                "Dağıtım sisteminden bağlı lisanssız santraller, piyasa katılımcısı bazlı",
            article: "madde 2/1 (ç)",
        },
    ],
    "kupst.coefficient.aggregatorGroup": [
        {
            ...decided,
            value: 0.05,
            appliesTo: "Dengeleme birimi olmak üzere oluşturulan topluluklar",
            article: "madde 2/1 (b)",
        },
    ],
    "kupst.coefficient.consumption": [
        {
            ...consumption,
            value: 0.01,
            appliesTo: "Tüketim kapsamındaki birimler",
            article: "madde 2/1 (e), geçici madde 1",
        },
    ],
    "plan.intradayGateBeforeDelivery": [
        {
            market: "TR",
            value: 60,
            unit: "minutes",
            appliesTo: "Gün içi piyasası katılımcıları",
            validFrom: "2018-10-01",
            source: epiasIntradayGate,
            article: "kapı kapanış süresi",
            also: [
                {
                    source: amendmentMarch2015,
                    article: "madde 30 (Yönetmelik 66/A-1 (f))",
                },
            ],
        },
    ],
    "plan.updateAfterIntradayGate": [
        {
            market: "TR",
            value: 30,
            unit: "minutes",
            appliesTo: "KGÜP bildiren bütün piyasa katılımcıları",
            validFrom: "2026-10-19",
            source: amendmentOctober2026,
            article: "Yönetmelik 69/1",
        },
    ],
    "balancing.quarterHour": [
        {
            market: "TR",
            value: 15,
            unit: "minutes",
            appliesTo: "Dengeleme güç piyasasında uzlaştırma dönemi",
            validFrom: "2028-01-01",
            source: amendmentDecember2026,
            article: "madde 5 (geçici madde 40)",
            also: [
                {
                    source: amendment2025,
                    article:
                        "madde 12 ve 19 (Yönetmelik 91/2 ve geçici madde 40)",
                },
            ],
        },
    ],
} satisfies Record<string, readonly [MarketRule, ...MarketRule[]]>;

export type MarketRuleId = keyof typeof registered;
export const marketRules: Record<
    MarketRuleId,
    readonly [MarketRule, ...MarketRule[]]
> = registered;

// Days are compared as text, and a date field also accepts the year 20270.
const isDay = (day: string) => /^\d{4}-\d{2}-\d{2}$/.test(day);

export function ruleOn(id: MarketRuleId, day: string): MarketRule | undefined {
    if (!isDay(day)) return undefined;
    return marketRules[id].find(
        ({ validFrom, validUntil }) =>
            validFrom <= day && (!validUntil || day <= validUntil),
    );
}

// The version in force on the day, or the one still to come.
export function ruleOnOrAfter(id: MarketRuleId, day: string): MarketRule {
    return ruleOn(id, day) ?? marketRules[id].at(-1)!;
}

// Earliest primary-text comparison date across active or upcoming versions of a page's rules.
export function checkedOnDay(
    ids: readonly [MarketRuleId, ...MarketRuleId[]],
    day: string,
    rules: Record<
        MarketRuleId,
        readonly [MarketRule, ...MarketRule[]]
    > = marketRules,
): string {
    const dates = ids.flatMap((id) => {
        const versions = rules[id];
        const current = versions.filter(
            ({ validUntil }) => !validUntil || validUntil >= day,
        );
        return (current.length > 0 ? current : [versions.at(-1)!]).map(
            ({ source }) => source.readOn,
        );
    });
    return dates.reduce((earliest, current) =>
        current < earliest ? current : earliest,
    );
}
