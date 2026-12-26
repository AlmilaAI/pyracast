import { imbalanceOfHour, imbalanceRules } from "@/lib/imbalance";
import { kupstOfHour, kupstRules } from "@/lib/kupst";
import type { MarketRuleBook } from "@/lib/market-rules";
import { prices } from "./hour-prices";
import { konya } from "./places";
import { solarDay } from "./solar";

const { day, hours, systemDirection } = prices;
const output = solarDay(konya, day, 10).hours;
const roundMwh = (n: number) => Number(n.toFixed(2));
const cloud: Record<number, number> = { 12: -0.5, 13: -2, 14: -1.5, 15: -0.5 };

export function pricedDay(rules: MarketRuleBook) {
    const deviation = kupstRules(rules, "licensed", false, day);
    const imbalance = imbalanceRules(rules, systemDirection, day);
    if (!deviation || !imbalance) return null;

    const columns = hours.map(({ hour, ...price }) => {
        const soldMwh = roundMwh(output[hour]!.fixed);
        const cost = (change: number, revise = false) => {
            const producedMwh = roundMwh(soldMwh + change);
            const planMwh = revise ? producedMwh : soldMwh;
            const { netLoss } = imbalanceOfHour(
                {
                    ...price,
                    soldMwh,
                    producedMwh,
                    direction: systemDirection,
                    inGroup: false,
                },
                imbalance,
            );
            const { amount } = kupstOfHour(
                { ...price, planMwh, producedMwh },
                deviation,
            );
            return { change, loss: netLoss, charge: amount };
        };
        const outage = hour >= 11 && hour < 14 ? -roundMwh(soldMwh / 4) : 0;
        return {
            hour,
            soldMwh,
            costs: {
                short: cost(-1),
                extra: cost(1),
                cloud: cost(cloud[hour] ?? 0),
                fault: cost(outage),
                // The fault starts at 11.00, after that hour's KGÜP gate closed.
                revised: cost(outage, hour > 11),
            },
        };
    });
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
