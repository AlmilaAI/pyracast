import { plantDay, shiftDay } from "@/lib/format/time";
import { ruleOn, gateRuleIds, type MarketRuleBook } from "@/lib/market-rules";
import {
    clock,
    deliveryMinute,
    firstOpen,
    gatesOf,
    hourSpan,
    planState,
    saleState,
    timeLeft,
} from "../gates";

const dayMinutes = 1440;
// The track enlarges the last two hours before delivery.
export const ahead = 120;

export const plants = {
    licensed: { name: "Lisanslı GES", sells: true },
    aggregator: { name: "Toplayıcıya bağlı", sells: true },
    distribution: { name: "Lisanssız, dağıtım", sells: false },
    transmission: { name: "Lisanssız, iletim", sells: false },
} as const;
export type Plant = keyof typeof plants;

// Minutes of the delivery day; the evening before is negative.
export function gatesFor(rules: MarketRuleBook, day: string) {
    const eve = shiftDay(day, -1);
    const evening = gatesOf(rules, eve);
    const delivery = gatesOf(rules, day);
    const withoutAccess = ruleOn(rules, gateRuleIds.planWithoutAccess, eve);
    const orders = ruleOn(rules, gateRuleIds.instructions, eve);
    if (!evening || !delivery || !withoutAccess || !orders) return null;
    return {
        ...evening,
        intradayGate: delivery.intradayGate,
        planGate: delivery.planGate,
        withoutAccess: withoutAccess.value - dayMinutes,
        orders: orders.value - dayMinutes,
    };
}
export type DayLight = {
    place: string;
    rise: number;
    set: number;
    hours: readonly { hour: number; weight: number }[];
};
type Gates = NonNullable<ReturnType<typeof gatesFor>>;
type DatedGate = Gates & { day: string; daylight?: DayLight };
export type DatedGates = readonly DatedGate[];

export function datedGates(
    rules: MarketRuleBook,
    today: string,
    daylightOf?: (day: string) => DayLight,
): DatedGates {
    return [0, 1, 2].flatMap((offset) => {
        const day = shiftDay(today, offset);
        const gates = gatesFor(rules, day);
        return gates
            ? [
                  {
                      ...gates,
                      day,
                      ...(daylightOf ? { daylight: daylightOf(day) } : {}),
                  },
              ]
            : [];
    });
}

export type State = {
    plant: Plant;
    // An hour the reader chose, else the first sunny one that is still open.
    pick?: { day?: string; hour: number };
    // TEİAŞ gave an instruction or listed a constraint for the shown hour.
    ordered: boolean;
    // A time the reader tries out in place of the present.
    example?: { day?: string; at: number };
};
export const start: State = { plant: "licensed", ordered: false };

// Pure-trig Konya (37.87°N, 32.48°E, UTC+3) daylight fallback when a date falls outside
// the server-precomputed datedGates window, keeping suncalc out of the client bundle.
function konyaFallbackDaylight(day: string): DayLight {
    const date = new Date(`${day}T00:00:00Z`);
    const startOfYear = Date.UTC(date.getUTCFullYear(), 0, 0);
    const ordinal = (date.getTime() - startOfYear) / 86_400_000;
    const angle = (2 * Math.PI * (ordinal - 81)) / 365;
    const equation =
        9.87 * Math.sin(2 * angle) -
        7.53 * Math.cos(angle) -
        1.5 * Math.sin(angle);
    const dec = 0.4093 * Math.sin(angle);
    const lat = (37.87 * Math.PI) / 180;
    const noon = 720 + (45 - 32.48) * 4 - equation;
    const cosH = Math.min(
        1,
        Math.max(
            -1,
            (Math.sin((-0.833 * Math.PI) / 180) -
                Math.sin(lat) * Math.sin(dec)) /
                (Math.cos(lat) * Math.cos(dec)),
        ),
    );
    const half = (Math.acos(cosH) * 720) / Math.PI;
    const rise = Math.max(0, Math.round(noon - half));
    const set = Math.min(1439, Math.round(noon + half));
    const raw: { hour: number; energy: number }[] = [];
    for (let hour = 0; hour < 24; hour++) {
        let energy = 0;
        for (let step = 0; step < 12; step++) {
            const m = hour * 60 + step * 5 + 2.5;
            const ha = ((m - noon) / 720) * Math.PI;
            const sinAlt =
                Math.sin(lat) * Math.sin(dec) +
                Math.cos(lat) * Math.cos(dec) * Math.cos(ha);
            if (sinAlt > 0) energy += sinAlt;
        }
        if (energy > 0) raw.push({ hour, energy });
    }
    const peak = Math.max(1e-6, ...raw.map((item) => item.energy));
    return {
        place: "Konya",
        rise,
        set,
        hours: raw.map(({ hour, energy }) => ({
            hour,
            weight: Math.max(4, Math.round((energy / peak) * 100)),
        })),
    };
}

export function viewOf(dated: DatedGates, now: Date, state: State) {
    const today = plantDay("Europe/Istanbul", 0, now);
    const tomorrow = shiftDay(today, 1);
    const { example, pick, plant } = state;
    const read = (day: string) => {
        const exact = dated.find((entry) => entry.day === day);
        const gates = exact ?? dated.at(-1)!;
        const at = example ? example.at : deliveryMinute(now, day);
        const open = (hour: number) => planState(gates, at, hour);
        const daylight = exact?.daylight ?? konyaFallbackDaylight(day);
        const sunny = daylight.hours.map((entry) => entry.hour);
        const first = firstOpen(sunny, open);
        const picked =
            pick &&
            (pick.day ?? day) === day &&
            (example || first !== undefined || open(pick.hour).open)
                ? pick.hour
                : undefined;
        return {
            day,
            gates,
            daylight,
            sunny,
            at,
            first,
            picked,
        };
    };
    let shown = read(example?.day ?? today);
    if (!example && shown.first === undefined && shown.picked === undefined)
        shown = read(tomorrow);
    const { day, gates, daylight, sunny, at, first, picked } = shown;
    const hour = picked ?? first ?? sunny.at(-1)!;
    const weights = new Map(
        daylight?.hours.map((entry) => [entry.hour, entry.weight]) ?? [],
    );
    const { sells } = plants[plant];
    const canOrder =
        at >= gates.orders && planState(gates, at, hour).step === "update";
    // An instruction belongs to the hour it was given for, not to the next one.
    const ordered =
        state.ordered && canOrder && (!pick || picked !== undefined);
    return {
        plant,
        day,
        tomorrow: day === tomorrow,
        daylight,
        at,
        hour,
        sunny,
        gates,
        example: !!example,
        automatic: picked === undefined && first !== undefined,
        canOrder,
        ordered,
        sale: sells ? saleState(gates, at, hour) : null,
        plan: planState(gates, at, hour, ordered),
        hours: sunny.map((id) => {
            const plan = planState(gates, at, id, ordered && id === hour).open;
            const sale = sells ? saleState(gates, at, id).open : plan;
            return { id, sale, plan, weight: weights.get(id) };
        }),
    };
}
export type View = ReturnType<typeof viewOf>;

// One line of the answer: words, the figure that counts, words.
type Piece = readonly [before: string, figure?: string, after?: string];

function saleIs({ sale, at }: View) {
    if (!sale) return null;
    if (sale.opens !== undefined) return { opens: timeLeft(sale.opens - at) };
    return sale.open ? { left: timeLeft(sale.close - at) } : {};
}

export function answerOf(view: View): Piece[] {
    const { plan, at } = view;
    const sale = saleIs(view);
    const planned: Piece = plan.open
        ? ["plan ", timeLeft(plan.close - at), " açık."]
        : [plan.step === "frozen" ? "plan kilitli." : "plan kapandı."];
    if (!sale) return [planned];
    if (sale.opens) return [["satış ", sale.opens, " sonra açılır,"], planned];
    if (sale.left)
        return [["satış ", sale.left, plan.open ? "," : " açık,"], planned];
    return plan.step === "shut"
        ? [["satış ve plan"], ["kapandı."]]
        : [["satış kapandı,"], planned];
}

const textOf = (piece: Piece) => piece.join("");
export const answerText = (view: View) => answerOf(view).map(textOf).join(" ");
export const leadOf = ({ tomorrow, example, hour }: View) =>
    `${tomorrow && !example ? "yarın " : ""}${hourSpan(hour)} için`;

export function adviceOf({ plant, plan, sale, ordered }: View) {
    if (plant === "distribution")
        return "Bildirimi görevli tedarik şirketiniz yapar. Değişikliği ona iletin.";
    if (plant === "aggregator")
        return "Satışı ve planı toplayıcınız yönetir. Değişikliği ona iletin.";
    if (ordered)
        return "TEİAŞ talimatı veya kısıt bu saatin planını kesinleştirdi.";
    if (!plan.open)
        return sale
            ? "Bu saat artık düzeltilemez. Fark, dengesizliğe ve plandan sapma bedeline (KÜPST) yansır."
            : "Bu saatin planı artık düzeltilemez.";
    if (plant === "transmission")
        return plan.step === "first"
            ? "Planı sisteme kendiniz girersiniz."
            : "Yönetmelik bu düzeltmeyi lisans sahiplerine tanıyor. Siz de yapabilir misiniz, TEİAŞ'a sorun.";
    if (sale!.open)
        return "Satışı değiştirmek planı güncellemez. İkisini ayrı ayrı düzeltin.";
    return sale!.opens !== undefined
        ? "Satışı gün içi piyasa (GİP) açılınca düzeltirsiniz."
        : "Planı düzeltebilirsiniz ama bu, satış açığını kapatmaz.";
}

export const clockOf = ({ example, at }: View) =>
    `${example ? "Örnek saat" : "Şimdi"} ${clock(at)}`;

export function summaryOf(view: View) {
    return [
        `${plants[view.plant].name} · ${clockOf(view)}`,
        `${leadOf(view)} ${answerText(view)}`,
        adviceOf(view),
    ].join("\n");
}

export function linkFields(view: View) {
    const { hour, plant, example, at, ordered } = view;
    return {
        hour,
        plant,
        ...(example && { at }),
        ...(ordered && { ordered: 1 }),
    };
}

const whole = (text: string | null, from: number, to: number) => {
    const value = Number(text);
    return text === String(value) &&
        Number.isInteger(value) &&
        value >= from &&
        value <= to
        ? value
        : undefined;
};

export function openLink(params: URLSearchParams | null): State {
    const hour = whole(params?.get("hour") ?? null, 0, 23);
    const plant = params?.get("plant");
    if (hour === undefined || !plant || !Object.hasOwn(plants, plant))
        return start;
    const at = whole(params!.get("at"), -ahead, dayMinutes - 1);
    return {
        plant: plant as Plant,
        pick: { hour },
        ordered: params!.get("ordered") === "1",
        ...(at !== undefined && { example: { at } }),
    };
}
