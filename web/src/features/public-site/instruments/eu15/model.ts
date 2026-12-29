const QUARTER_LABELS = [":00", ":15", ":30", ":45"] as const;
export type QuarterIndex = 0 | 1 | 2 | 3;
export type QuarterTenths = readonly [number, number, number, number];

export const HOURLY_TOTAL_TENTHS = 60;
export const QUARTER_MIN_TENTHS = 0;
export const QUARTER_MAX_TENTHS = 30;
const UNIFORM_QUARTER_TENTHS = 15;
export const DEFAULT_QUARTER_TENTHS: QuarterTenths = [22, 9, 23, 6];

export const STAGE_6A_PRESETS = [
    {
        id: "cloud",
        label: "Broken cloud",
        tenths: [22, 9, 23, 6] as QuarterTenths,
    },
    {
        id: "ramp",
        label: "Clear morning ramp",
        tenths: [9, 13, 17, 21] as QuarterTenths,
    },
    {
        id: "flat",
        label: "Flat steady hour",
        tenths: [15, 15, 15, 15] as QuarterTenths,
    },
] as const;

export const PRICE_MIN_EUR = -150;
export const PRICE_MAX_EUR = 60;
export const PRICE_STEP_EUR = 5;
export const DEFAULT_PRICE_EUR = -45;
export const SDAC_FLOOR_EUR = -600;
export const EEG_AWARD_EUR = 70;
export const EEG_MARKET_VALUE_EUR = 50;
export const EEG_PREMIUM_EUR = Math.max(
    0,
    EEG_AWARD_EUR - EEG_MARKET_VALUE_EUR,
);
export const FIXED_PPA_EUR = 65;

export type ContractRegime = "merchant" | "eeg" | "fixed-ppa";
export type DispatchAction = "inject" | "curtail";

export const CONTRACT_REGIMES: readonly {
    id: ContractRegime;
    label: string;
    shortRule: string;
}[] = [
    {
        id: "merchant",
        label: "Merchant / spot",
        shortRule: "Direct spot exposure; breakeven at €0/MWh.",
    },
    {
        id: "eeg",
        label: "EEG / 0-floor subsidy",
        shortRule:
            "Illustrative €70/MWh award & €50/MWh market value (+€20/MWh premium); § 51 cuts support below €0/MWh.",
    },
    {
        id: "fixed-ppa",
        label: "Fixed PPA — sold D-1",
        shortRule:
            "Illustrative €65/MWh D-1 sale; curtailment assumes full intraday buyback.",
    },
];

function distributeInteger(
    total: number,
    weights: readonly [number, number, number],
): [number, number, number] {
    const sum = weights[0] + weights[1] + weights[2];
    if (total === 0 || sum === 0) return [0, 0, 0];
    const shares = weights.map((weight, i) => {
        const exact = (total * weight) / sum;
        const floor = Math.min(weight, Math.floor(exact));
        return { i, floor, remainder: exact - floor, cap: weight };
    });
    let remaining = total - shares.reduce((acc, item) => acc + item.floor, 0);
    const ranked = [...shares].sort(
        (a, b) => b.remainder - a.remainder || a.i - b.i,
    );
    for (const item of ranked) {
        if (remaining <= 0) break;
        if (item.floor < item.cap) {
            item.floor += 1;
            remaining -= 1;
        }
    }
    return [shares[0]!.floor, shares[1]!.floor, shares[2]!.floor];
}

// Keeps the 4 quarter-hours locked to exactly 6.0 MWh (60 integer tenths) while
// each quarter stays within [0.0, 3.0] MWh.
export function rebalanceTenths(
    current: QuarterTenths,
    index: QuarterIndex,
    nextTarget: number,
): QuarterTenths {
    const target = Math.max(
        QUARTER_MIN_TENTHS,
        Math.min(QUARTER_MAX_TENTHS, Math.round(nextTarget)),
    );
    const delta = target - current[index];
    if (delta === 0) return current;
    const others = ([0, 1, 2, 3] as QuarterIndex[]).filter((i) => i !== index);
    const next: [number, number, number, number] = [
        current[0],
        current[1],
        current[2],
        current[3],
    ];
    next[index] = target;
    if (delta > 0) {
        const weights = others.map((i) => current[i]) as [
            number,
            number,
            number,
        ];
        const reductions = distributeInteger(delta, weights);
        others.forEach((quarter, pos) => {
            next[quarter] = current[quarter] - reductions[pos]!;
        });
    } else {
        const weights = others.map((i) => QUARTER_MAX_TENTHS - current[i]) as [
            number,
            number,
            number,
        ];
        const additions = distributeInteger(-delta, weights);
        others.forEach((quarter, pos) => {
            next[quarter] = current[quarter] + additions[pos]!;
        });
    }
    return next;
}

type QuarterMetric = {
    index: QuarterIndex;
    label: (typeof QUARTER_LABELS)[number];
    tenths: number;
    powerTenthsMw: number;
    signedErrorTenths: number;
    absErrorTenths: number;
};

export type Stage6aSummary = {
    quarters: readonly QuarterMetric[];
    hourlySumTenths: number;
    hourlyErrorTenths: number;
    sumAbsQuarterErrorTenths: number;
};

export function evaluateStage6a(tenths: QuarterTenths): Stage6aSummary {
    const quarters = ([0, 1, 2, 3] as QuarterIndex[]).map((index) => {
        const value = tenths[index];
        const signedErrorTenths = value - UNIFORM_QUARTER_TENTHS;
        return {
            index,
            label: QUARTER_LABELS[index],
            tenths: value,
            powerTenthsMw: value * 4,
            signedErrorTenths,
            absErrorTenths: Math.abs(signedErrorTenths),
        };
    });
    const hourlySumTenths = quarters.reduce((acc, q) => acc + q.tenths, 0);
    const hourlyErrorTenths = hourlySumTenths - HOURLY_TOTAL_TENTHS;
    const sumAbsQuarterErrorTenths = quarters.reduce(
        (acc, q) => acc + q.absErrorTenths,
        0,
    );
    return {
        quarters,
        hourlySumTenths,
        hourlyErrorTenths,
        sumAbsQuarterErrorTenths,
    };
}

export type Stage6bSummary = {
    regime: ContractRegime;
    priceEurPerMwh: number;
    volumeTenthsMwh: number;
    injectCents: number;
    curtailCents: number;
    activeCents: number;
    curtailAdvantageCents: number;
    thresholdLabel: string;
    thresholdEurPerMwh: number;
    breakevenNote: string;
    shouldCurtail: boolean;
};

// Exact integer cent arithmetic: (tenths / 10 MWh) * (price EUR/MWh) * 100 cents/EUR
// = tenths * price * 10 exact integer euro cents. Signed prices pass through unclamped.
function revenueCents(volumeTenthsMwh: number, eurPerMwh: number): number {
    return volumeTenthsMwh * eurPerMwh * 10;
}

export function evaluateStage6b(
    regime: ContractRegime,
    priceEurPerMwh: number,
    action: DispatchAction,
    volumeTenthsMwh: number = HOURLY_TOTAL_TENTHS,
): Stage6bSummary {
    const price = Math.round(priceEurPerMwh);
    let injectCents: number;
    let curtailCents: number;
    let thresholdLabel: string;
    let breakevenNote: string;

    if (regime === "merchant") {
        injectCents = revenueCents(volumeTenthsMwh, price);
        curtailCents = 0;
        thresholdLabel = "Breakeven";
        breakevenNote =
            "Breakeven is €0/MWh (before variable curtailment costs). Below €0/MWh, exporting pays the market.";
    } else if (regime === "eeg") {
        // Under EEG Anlage 1, the market premium is max(0, reference value - solar market value).
        // Under EEG § 51 Abs. 1, the reference value drops to €0 when spot < €0/MWh, removing the premium.
        const unitRate = price < 0 ? price : price + EEG_PREMIUM_EUR;
        injectCents = revenueCents(volumeTenthsMwh, unitRate);
        curtailCents = 0;
        thresholdLabel = "Support cutoff";
        breakevenNote = `Discontinuous cliff at €0/MWh: at €0/MWh or above you earn spot + €${EEG_PREMIUM_EUR}/MWh illustrative market premium (€${EEG_AWARD_EUR} award minus €${EEG_MARKET_VALUE_EUR} solar market value); below €0/MWh, EEG § 51 removes support and bare negative spot applies.`;
    } else {
        injectCents = revenueCents(volumeTenthsMwh, FIXED_PPA_EUR);
        curtailCents = revenueCents(volumeTenthsMwh, FIXED_PPA_EUR - price);
        thresholdLabel = "Buyback breakeven";
        breakevenNote =
            "Buyback breakeven is €0/MWh: curtailing beats delivering only when you buy back the full D-1 volume intraday below €0/MWh.";
    }

    const activeCents = action === "inject" ? injectCents : curtailCents;
    const curtailAdvantageCents = curtailCents - injectCents;
    return {
        regime,
        priceEurPerMwh: price,
        volumeTenthsMwh,
        injectCents,
        curtailCents,
        activeCents,
        curtailAdvantageCents,
        thresholdLabel,
        thresholdEurPerMwh: 0,
        breakevenNote,
        shouldCurtail: price < 0,
    };
}

function formatTenths(tenths: number, unit: string, signed = false): string {
    const abs = Math.abs(Math.trunc(tenths));
    const whole = Math.floor(abs / 10);
    const frac = abs % 10;
    const text = `${whole}.${frac} ${unit}`;
    if (tenths < 0) return `−${text}`;
    if (signed && tenths > 0) return `+${text}`;
    return text;
}

export function formatMwh(tenths: number, signed = false): string {
    return formatTenths(tenths, "MWh", signed);
}

export function formatMw(tenthsMw: number): string {
    return formatTenths(tenthsMw, "MW", false);
}

const wholeEurFormat = new Intl.NumberFormat("en-US", {
    useGrouping: true,
    maximumFractionDigits: 0,
});

export function formatEurCents(cents: number, signed = false): string {
    const abs = Math.abs(Math.trunc(cents));
    const whole = Math.floor(abs / 100);
    const frac = String(abs % 100).padStart(2, "0");
    const grouped = wholeEurFormat.format(whole);
    if (cents < 0) return `−€${grouped}.${frac}`;
    if (signed && cents > 0) return `+€${grouped}.${frac}`;
    return `€${grouped}.${frac}`;
}

export function formatPrice(eurPerMwh: number): string {
    const abs = Math.abs(Math.round(eurPerMwh));
    if (eurPerMwh < 0) return `−€${abs}/MWh`;
    if (eurPerMwh > 0) return `+€${abs}/MWh`;
    return "€0/MWh";
}
