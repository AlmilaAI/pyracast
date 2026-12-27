import { plantDay, shiftDay } from "@/lib/format/time";
import {
    gateRuleIds,
    isIsoDay,
    ruleOn,
    type MarketRuleBook,
} from "@/lib/market-rules";
import {
    clock,
    deliveryMinute,
    firstOpen,
    gatesOf,
    planState,
    saleState,
    sunHours,
    timeLeft,
} from "../gates";

export const dayMinutes = 1440;
export const plants = {
    licensed: "Lisanslı",
    aggregator: "Toplayıcıya bağlı",
    distribution: "Lisanssız · dağıtım",
    transmission: "Lisanssız · iletim",
};
export type Plant = keyof typeof plants;
export const showsSales = (plant: Plant) =>
    plant === "licensed" || plant === "aggregator";
type Selection = {
    day: string;
    hour: number;
    frozen: boolean;
};
export type View =
    | { mode: "live"; selected?: Selection; day?: string }
    | ({ mode: "example"; at: number; delayed: boolean } & Selection);

export function readView(params: URLSearchParams | null) {
    if (!params) return;
    const day = params.get("day");
    const plant = params.get("plant");
    const hour = Number(params.get("hour"));
    const at = Number(params.get("at"));
    const frozen = params.get("frozen");
    const delayed = params.get("delayed");
    if (
        !day ||
        !isIsoDay(day) ||
        !plant ||
        !Object.hasOwn(plants, plant) ||
        String(hour) !== params.get("hour") ||
        !Number.isInteger(hour) ||
        hour < 0 ||
        hour > 23 ||
        String(at) !== params.get("at") ||
        !Number.isInteger(at) ||
        at < -dayMinutes ||
        at >= dayMinutes ||
        (frozen !== "0" && frozen !== "1") ||
        (delayed !== "0" && delayed !== "1")
    )
        return;
    return {
        plant: plant as Plant,
        view: {
            mode: "example",
            day,
            hour,
            at,
            frozen: frozen === "1",
            delayed: delayed === "1",
        } as const,
    };
}

export function schedule(rules: MarketRuleBook, day: string, delayed = false) {
    const eve = shiftDay(day, -1);
    const previous = gatesOf(rules, eve);
    const delivery = gatesOf(rules, day);
    const regional = ruleOn(rules, gateRuleIds.planWithoutAccess, eve);
    const orders = ruleOn(rules, gateRuleIds.instructions, eve);
    const delay = ruleOn(rules, "market.dayAheadMaxDelay", eve);
    if (!previous || !delivery || !regional || !orders || (delayed && !delay))
        return;
    const slip = delayed ? delay!.value : 0;
    return {
        ...previous,
        offers: previous.offers + slip,
        results: previous.results + slip,
        regional: regional.value - dayMinutes,
        orders: orders.value - dayMinutes,
        intradayGate: delivery.intradayGate,
        planGate: delivery.planGate,
    };
}

export function resolveView(rules: MarketRuleBook, now: Date, view: View) {
    const today = plantDay("Europe/Istanbul", 0, now);
    const tomorrow = shiftDay(today, 1);
    const selected = view.mode === "example" ? view : view.selected;
    const target = selected?.day ?? view.day;
    const pinned = target === today || target === tomorrow;
    const delayed = view.mode === "example" && view.delayed;
    function forDay(day: string) {
        const gates = schedule(rules, day, delayed);
        if (!gates) return;
        const at = view.mode === "example" ? view.at : deliveryMinute(now, day);
        const sunny = sunHours(day);
        const first = firstOpen(sunny, (hour) => planState(gates, at, hour));
        const picked = selected?.day === day ? selected : undefined;
        const hour = picked?.hour ?? first ?? sunny.at(-1)!;
        const sale = saleState(gates, at, hour);
        const frozen =
            !!picked?.frozen &&
            at >= gates.orders &&
            at < hour * 60 - gates.planGate;
        const plan = planState(gates, at, hour, frozen);
        return {
            today,
            tomorrow,
            day,
            at,
            hour,
            automatic: !picked && first !== undefined,
            sunny,
            gates,
            sale,
            plan,
            frozen,
            delayed,
        };
    }
    if (view.mode === "example") return forDay(view.day);
    if (pinned) return forDay(target);
    const current = forDay(today);
    return current && !current.automatic ? forDay(tomorrow) : current;
}
export type Reading = NonNullable<ReturnType<typeof resolveView>>;

export function verdict({ sale, plan, gates, at }: Reading, plant: Plant) {
    const until = (close: number) => timeLeft(close - at) + " kaldı";
    type GateLabel = [label: string, status: string, minute: number];
    const trade: GateLabel =
        sale.step === "bilateral"
            ? ["İkili anlaşma", until(sale.close), sale.close]
            : sale.step === "wait"
              ? [
                    "GİP açılışı",
                    timeLeft(sale.opens - at) + " sonra",
                    sale.opens,
                ]
              : [
                    sale.step === "offer" ? "GÖP teklifi" : "GİP",
                    sale.open ? until(sale.close) : "Kapandı",
                    sale.close,
                ];
    const update: GateLabel = [
        plan.step === "first" ? "İlk bildirim" : "KGÜP",
        plan.open
            ? until(plan.close)
            : plan.step === "frozen"
              ? "Kilitli"
              : "Kapandı",
        plan.close,
    ];
    const next = advice(plant, plan, sale, gates.intradayOpen);
    return { trade, update, next };
}

function advice(
    plant: Plant,
    plan: Reading["plan"],
    sale: Reading["sale"],
    open: number,
) {
    if (plant === "distribution")
        return "Değişikliği görevli tedarik şirketinize iletin.";
    if (plant === "aggregator")
        return "Satışı ve planı toplayıcınız yönetir. Değişikliği ona iletin.";
    if (plant === "transmission")
        return "Yetkinizle kendi planınızı bildirirsiniz.";
    if (plan.step === "frozen")
        return "Talimat veya kısıt bu saatin planını kesinleştirdi.";
    if (!plan.open)
        return "Bu saat için iki süre de doldu. Sonraki saati kontrol edin.";
    switch (sale.step) {
        case "shut":
            return "Satış kapandı. Planı hâlâ güncelleyebilirsiniz.";
        case "offer":
            return "Teklifinizi hazırlayın. İlk planı bildirmek için süre daha uzun.";
        case "intraday":
            return "Satış ve plan açık. Birini değiştirmek diğerini güncellemez.";
        default:
            return (
                "Satışı GİP'te " +
                clock(open) +
                " itibarıyla düzeltebilirsiniz."
            );
    }
}

type Step = [
    id: keyof typeof gateRuleIds,
    minute: number,
    label: string,
    system: string,
];
function dailySteps(gates: Reading["gates"]): Step[] {
    return [
        ["offers", gates.offers, "GÖP teklifi", "EPİAŞ GÖP"],
        ["results", gates.results, "Kesin fiyat", "EPİAŞ GÖP"],
        [
            "planWithoutAccess",
            gates.regional,
            "PYS erişimi yoksa bildirim",
            "BYTM",
        ],
        ["plan", gates.plan, "KGÜP ve EAK", "TPYS"],
        ["bilateral", gates.bilateral, "İkili anlaşma", "EPİAŞ"],
        ["instructions", gates.orders, "Talimat başlangıcı", "TEİAŞ"],
        ["intradayOpen", gates.intradayOpen, "GİP açılışı", "EPİAŞ GİP"],
    ];
}

export function nextDailyStep(reading: Reading, rules: MarketRuleBook) {
    const { at, day } = reading;
    const gates = at < 0 ? reading.gates : schedule(rules, shiftDay(day, 1));
    const now = at < 0 ? at : at - dayMinutes;
    const next =
        gates &&
        dailySteps(gates)
            .sort((a, b) => a[1] - b[1])
            .find(([, minute]) => minute > now);
    if (next)
        return (
            next[2] +
            " · " +
            clock(next[1]) +
            " · " +
            timeLeft(next[1] - now) +
            " kaldı"
        );
}

export function stepsOf(reading: Reading) {
    const { gates, at, hour } = reading;
    const events: Step[] = [
        ...dailySteps(gates),
        [
            "intradayGate",
            hour * 60 - gates.intradayGate,
            "GİP kapanışı",
            "EPİAŞ GİP",
        ],
        ["updateAfter", hour * 60 - gates.planGate, "Son güncelleme", "TPYS"],
    ];
    events.sort((a, b) => a[1] - b[1]);
    const next = events.find(
        ([id, minute]) =>
            minute > at && !(id === "updateAfter" && reading.frozen),
    );
    return { events, next };
}
