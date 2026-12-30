import { konya } from "@/features/public-site/places";
import { solarDay } from "@/features/public-site/solar";
import type { DayLight } from "./model";

export function konyaDaylight(day: string): DayLight {
    const computed = solarDay(konya, day);
    const maxOutput = Math.max(
        0,
        ...computed.hours.map((entry) => entry.fixed),
    );
    const hours: { hour: number; weight: number }[] = [];
    for (let hour = 0; hour < 24; hour++) {
        const output = computed.hours[hour]!.fixed;
        if (!computed.daylight[hour] || output <= 0 || maxOutput <= 0) continue;
        hours.push({
            hour,
            weight: Math.max(4, Math.round((output / maxOutput) * 100)),
        });
    }
    return {
        place: konya.name,
        rise: computed.rise,
        set: computed.set,
        hours,
    };
}
