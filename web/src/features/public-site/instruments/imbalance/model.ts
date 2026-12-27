import {
    decimal,
    energy,
    energyPrice,
    money,
    percent,
} from "@/lib/content/figures";
import {
    imbalanceOfHour,
    imbalanceRules,
    systemDirections,
    type ImbalanceHour,
    type SystemDirection,
} from "@/lib/imbalance";
import {
    kupstOfHour,
    kupstRules,
    plantKinds,
    type PlantKind,
} from "@/lib/kupst";
import { isIsoDay, type MarketRuleBook } from "@/lib/market-rules";
import { formatDay, shiftDay } from "@/lib/format/time";
import { countsConsumption } from "@/features/public-site/kupst-input";
import {
    readImbalanceHour,
    type ImbalanceText,
} from "@/features/public-site/imbalance-input";
import tr from "@/features/public-site/imbalance-calculator.tr.json";
import {
    formatInputNumber,
    readNumber,
} from "@/features/public-site/number-input";
import { marketHours } from "../market-days";
import { hourSpan } from "../gates";

export type Fields = ImbalanceText & {
    day: string;
    hour: number;
    direction: SystemDirection;
    plant: PlantKind;
    plan: string;
    linked: number;
    group: number;
    faults: number;
};

export function yearView(day: string) {
    return day < "2027-01-01"
        ? {
              initialDay: "2026-12-10",
              compareWith: "2027-01-01",
              label: "2027'ye bak",
              provisional: false,
          }
        : {
              initialDay: day,
              compareWith: "2026-12-31",
              label: "2026'yla karşılaştır",
              provisional: true,
          };
}

export const sells = (plant: PlantKind) => !plant.startsWith("unlicensed");

// In surplus SMF is never above PTF, in deficit never below it, in balance equal.
export function onSide(direction: SystemDirection, ptf: string, smf: string) {
    const dayAhead = readNumber(ptf);
    const marginal = readNumber(smf);
    if ("problem" in dayAhead || "problem" in marginal) return smf;
    const gap = marginal.value - dayAhead.value;
    const fits =
        direction === "deficit"
            ? gap >= 0
            : direction === "surplus"
              ? gap <= 0
              : gap === 0;
    return fits ? smf : ptf;
}

// The prices settle the direction; only equal prices leave it open.
export function directionOf({
    direction,
    dayAheadPrice,
    systemMarginalPrice,
}: Pick<
    Fields,
    "direction" | "dayAheadPrice" | "systemMarginalPrice"
>): SystemDirection {
    const dayAhead = readNumber(dayAheadPrice);
    const marginal = readNumber(systemMarginalPrice);
    if ("problem" in dayAhead || "problem" in marginal) return direction;
    const gap = marginal.value - dayAhead.value;
    return gap > 0 ? "deficit" : gap < 0 ? "surplus" : direction;
}

export function prices(day: string, hour = 12) {
    const { dayAheadPrice, systemMarginalPrice, direction } = marketHours(
        day,
        hour,
        hour,
    )[0]!;
    return {
        day,
        hour,
        direction,
        dayAheadPrice: formatInputNumber(dayAheadPrice),
        systemMarginalPrice: formatInputNumber(systemMarginalPrice),
    };
}

export function readFields(fields: Fields, rules: MarketRuleBook) {
    const { day, plant, linked, group, faults } = fields;
    const direction = directionOf(fields);
    const im = isIsoDay(day) && imbalanceRules(rules, direction, day);
    const problems: Partial<Record<keyof Fields, string>> = {};
    if (!im) {
        const start = rules["market.priceCeiling"]![0].validFrom;
        const end = shiftDay(rules["balancing.quarterHour"]![0].validFrom, -1);
        problems.day =
            formatDay("tr", start, "long") +
            " – " +
            formatDay("tr", end, "long") +
            " arasında bir gün seçin.";
        return { problems };
    }
    const input = readImbalanceHour(fields, im);
    const plan = readNumber(linked ? fields.soldMwh : fields.plan);
    if ("problems" in input) {
        for (const [name, code] of Object.entries(input.problems)) {
            problems[name as keyof Fields] =
                code === "priceOutOfRange"
                    ? `${energyPrice(im.priceFloor.value)} ile ${energyPrice(im.priceCeiling.value)} arasında bir fiyat girin.`
                    : tr.problems[code];
        }
    }
    if (!linked && ("problem" in plan || plan.value < 0))
        problems.plan =
            "Sıfır veya pozitif bir plan girin. Ondalık için virgül kullanın.";
    // Decision 14907, article 1(3): an unlicensed plant has no net production.
    if (
        !countsConsumption(plant) &&
        "values" in input &&
        input.values.producedMwh < 0
    )
        problems.producedMwh = "Üretim sıfırdan küçük olamaz.";
    if (
        problems.producedMwh ||
        "problem" in plan ||
        plan.value < 0 ||
        "problems" in input
    )
        return { problems };
    const ku = kupstRules(rules, plant, !!faults, day);
    const hour = {
        ...input.values,
        direction,
        inGroup: !!group,
        planMwh: plan.value,
    };
    const settlement = imbalanceOfHour(hour, im);
    const charge = ku && kupstOfHour(hour, ku);
    return { problems, result: { hour, im, ku, settlement, charge } };
}
export type Result = NonNullable<ReturnType<typeof readFields>["result"]>;

export function restore(
    params: URLSearchParams | null,
    base: Fields,
    rules: MarketRuleBook,
) {
    if (!params) return base;
    const candidate = { ...base };
    for (const key of Object.keys(base) as (keyof Fields)[]) {
        const value = params.get(key);
        if (value === null || value.length > 32) return base;
        if (typeof base[key] === "number" && !/^(0|[1-9]\d?)$/.test(value))
            return base;
        Object.assign(candidate, {
            [key]: typeof base[key] === "number" ? Number(value) : value,
        });
    }
    if (
        !plantKinds.includes(candidate.plant) ||
        !systemDirections.includes(candidate.direction) ||
        candidate.hour > 23 ||
        Math.max(candidate.linked, candidate.faults, candidate.group) > 1 ||
        !readFields(candidate, rules).result
    )
        return base;
    return candidate;
}

export function perUnit(hour: ImbalanceHour, rules: Result["im"]) {
    const one = (producedMwh: number) =>
        imbalanceOfHour(
            { ...hour, producedMwh, soldMwh: 1, inGroup: false },
            rules,
        ).netLoss;
    return { short: one(0), long: one(2) };
}

export function profile(
    { hour, im, ku, charge }: Result,
    span: number,
    low: number,
) {
    const { soldMwh: sold, planMwh: plan, inGroup } = hour;
    const limit = inGroup ? im.groupLimit.value : 0;
    const tol = charge?.toleranceMwh ?? 0;
    const within = (n: number) => Math.min(span, Math.max(0, n));
    const loss = [
        low,
        within(sold * (1 - limit)),
        within(sold / (1 - limit)),
        span,
    ].map(
        (producedMwh) =>
            [
                producedMwh,
                imbalanceOfHour({ ...hour, producedMwh }, im).netLoss,
            ] as const,
    );
    const cost = ku
        ? [low, within(plan - tol), within(plan + tol), span].map(
              (producedMwh) =>
                  [
                      producedMwh,
                      kupstOfHour({ ...hour, producedMwh }, ku).amount,
                  ] as const,
          )
        : [];
    return { loss, cost };
}

export const tl = (value: number) =>
    Number.isInteger(value) ? decimal(value) + " TL" : money(value);

export function breakdown(
    fields: Fields,
    { settlement: s, im, ku, charge: c, hour }: Result,
) {
    const negative = s.kind === "negative";
    const factor = negative ? im.k : im.l;
    const outside = s.inGroup ? tr.output.netLossIndividual : tr.output.netLoss;
    const payment =
        s.epiasDirection === "takes"
            ? tr.output.epiasTakes
            : s.epiasDirection === "pays"
              ? tr.output.epiasPays
              : tr.output.epiasNone;
    const rows = [
        { id: "diff", step: "Üretim − satış", value: energy(s.imbalanceMwh) },
        ...(s.inGroup
            ? [
                  {
                      id: "group",
                      step: "DSG içinde (" + percent(im.groupLimit.value) + ")",
                      value: energy(s.inGroupMwh),
                      article: {
                          ...im.groupLimit,
                          article: im.groupLimit.source.title.split(" (")[0]!,
                      },
                  },
                  {
                      id: "billed",
                      step: "Grup dışında",
                      value: energy(s.billedMwh),
                  },
              ]
            : []),
        ...(s.kind === "balanced"
            ? []
            : [
                  {
                      id: "base",
                      step:
                          s.pricingCase === "positiveLowPrice"
                              ? "Borç tabanı"
                              : s.pricingCase === "negativeCeiling"
                                ? "Artırılmış tavan"
                                : "Esas fiyat",
                      value: energyPrice(s.basePrice),
                  },
                  {
                      id: "unit",
                      step:
                          "Birim fiyat (" +
                          (s.pricingCase === "positiveStandard" ? "−" : "+") +
                          percent(factor.value) +
                          ")",
                      value: energyPrice(s.unitPrice),
                      article: factor,
                  },
                  { id: "epias", step: payment, value: money(s.epiasAmount) },
                  {
                      id: "ptf",
                      step: negative
                          ? "Gün öncesi geliri"
                          : "PTF ile satılsaydı",
                      value: money(s.dayAheadAmount),
                  },
              ]),
        { id: "net", step: outside, value: money(s.netLoss) },
    ];
    const planRows =
        c && ku
            ? [
                  {
                      id: "difference",
                      step: "Plandan sapma",
                      value: energy(c.deviationMwh),
                  },
                  {
                      id: "tolerance",
                      step: "Tolerans (" + percent(ku.tolerance.value) + ")",
                      value: energy(c.toleranceMwh),
                      article: ku.tolerance,
                  },
                  {
                      id: "beyond",
                      step: "Toleransı aşan",
                      value: energy(c.beyondToleranceMwh),
                  },
                  {
                      id: "price",
                      step: "Esas fiyat",
                      value: energyPrice(c.price),
                      article: ku.priceFloor,
                  },
                  {
                      id: "charge",
                      step: "KÜPST (" + percent(ku.coefficient.value) + ")",
                      value: money(c.amount),
                      article: ku.coefficient,
                  },
              ]
            : [];
    const seller = sells(fields.plant);
    const summary = [
        formatDay("tr", fields.day, "long") + " · " + hourSpan(fields.hour),
        (seller ? `Satış ${energy(s.soldMwh)}, ` : "") +
            `üretim ${energy(s.producedMwh)}, plan ${energy(hour.planMwh)}`,
        `PTF ${energyPrice(s.dayAheadPrice)}, SMF ${energyPrice(s.systemMarginalPrice)}, ${tr.directions[s.direction]}`,
        ...[...(seller ? rows : []), ...planRows].map(
            (row) => row.step + "  " + row.value,
        ),
    ].join("\n");
    return { outside, summary, rows, planRows };
}
