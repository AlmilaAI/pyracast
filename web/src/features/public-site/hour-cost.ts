import { imbalanceOfHour, imbalanceRules } from "@/lib/imbalance";
import { kupstOfHour, kupstRules } from "@/lib/kupst";
import type { MarketRuleBook } from "@/lib/market-rules";
import { marketHours } from "./instruments/market-days";
import { konya } from "./places";
import { solarDay } from "./solar";

const day = "2026-12-10";
const hours = marketHours(day, 9, 16);
const output = solarDay(konya, day, 10).hours;
const roundMwh = (n: number) => Number(n.toFixed(2));
const cloud: Record<number, number> = { 12: -0.5, 13: -2, 14: -1.5, 15: -0.5 };

export function pricedDay(rules: MarketRuleBook) {
    const deviation = kupstRules(rules, "licensed", false, day);
    const settlement = hours.map(({ direction }) =>
        imbalanceRules(rules, direction, day),
    );
    if (!deviation || settlement.some((rule) => !rule)) return null;

    const columns = hours.flatMap(({ hour, direction, ...price }, index) => {
        const soldMwh = roundMwh(output[hour]!.fixed);
        const cost = (change: number, revise = false) => {
            const producedMwh = roundMwh(soldMwh + change);
            const planMwh = revise ? producedMwh : soldMwh;
            const { netLoss } = imbalanceOfHour(
                {
                    ...price,
                    soldMwh,
                    producedMwh,
                    direction,
                    inGroup: false,
                },
                settlement[index]!,
            );
            if (netLoss === null) return null;
            const { amount } = kupstOfHour(
                { ...price, planMwh, producedMwh },
                deviation,
            );
            return { change, loss: netLoss, charge: amount };
        };
        const outage = hour >= 11 && hour < 14 ? -roundMwh(soldMwh / 4) : 0;
        const short = cost(-1),
            extra = cost(1),
            cloudCost = cost(cloud[hour] ?? 0),
            fault = cost(outage);
        // The fault starts at 11.00, after that hour's KGÜP gate closed.
        const revised = cost(outage, hour > 11);
        if (!short || !extra || !cloudCost || !fault || !revised) return [];
        return {
            hour,
            soldMwh,
            costs: { short, extra, cloud: cloudCost, fault, revised },
        };
    });
    if (columns.length !== hours.length) return null;
    const scale = Math.max(
        ...columns.flatMap(({ costs }) =>
            Object.values(costs).map(({ loss, charge }) => loss + charge),
        ),
    );
    return {
        date: new Date(day).toLocaleDateString("tr-TR", {
            dateStyle: "long",
            timeZone: "Europe/Istanbul",
        }),
        columns,
        scale,
    };
}

export type PricedDay = NonNullable<ReturnType<typeof pricedDay>>;
