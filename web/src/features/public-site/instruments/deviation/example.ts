import { daysInMonth } from "@/lib/market-month";
import type { Energy } from "./input";

function rng(seed: number) {
    let a = seed;
    return () => {
        a |= 0;
        a = (a + 0x6d2b79f5) | 0;
        let t = Math.imul(a ^ (a >>> 15), 1 | a);
        t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
        return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
    };
}

// Seed-47 10 MW example plant from the face specification; never supplies market prices.
export function exampleValues(month: string): Map<number, Energy> {
    const r = rng(47 * 1000 + Number(month.slice(5)));
    const days = daysInMonth(month);
    const year = Number(month.slice(0, 4));
    const doy0 =
        (Date.UTC(year, Number(month.slice(5)) - 1, 1) - Date.UTC(year, 0, 1)) /
        86_400_000;
    const values = new Map<number, Energy>();
    for (let d = 0; d < days; d++) {
        const decl = 0.4093 * Math.sin((2 * Math.PI * (doy0 + d - 80)) / 365);
        const lat = 0.663;
        const s = r();
        const sky =
            s < 0.45
                ? 0.93 + 0.07 * r()
                : s < 0.75
                  ? 0.62 + 0.25 * r()
                  : 0.24 + 0.3 * r();
        const wide = sky > 0.9 ? 0.05 : sky > 0.6 ? 0.13 : 0.2;
        const err = (r() + r() + r() - 1.5) * 2 * wide;
        const moved = r() < 0.45 ? 9 + Math.floor(r() * 4) : 99;
        for (let h = 0; h < 24; h++) {
            const ha = ((h + 0.5 - 12.85) * Math.PI) / 12;
            const el =
                Math.sin(lat) * Math.sin(decl) +
                Math.cos(lat) * Math.cos(decl) * Math.cos(ha);
            const clear =
                el > 0 ? 10 * Math.min(1, 1.14 * Math.pow(el, 0.8)) : 0;
            const jitter = 1 + (r() - 0.5) * (sky > 0.9 ? 0.06 : 0.34);
            const out = Math.min(10, clear * sky * jitter);
            const sold = Math.min(10, Math.max(0, clear * (sky + err)));
            const plan = h >= moved ? sold + (out - sold) * 0.75 : sold;
            values.set(d * 24 + h, [
                String(Number(sold.toFixed(2))),
                String(Number(plan.toFixed(2))),
                clear ? String(Number(out.toFixed(2))) : "0",
            ]);
        }
    }
    return values;
}
