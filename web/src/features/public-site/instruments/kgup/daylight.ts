import {
    hourlyMeans,
    irradiance,
    solarDay,
} from "@/features/public-site/solar";
import type { DayLight } from "./model";

// Fixed panels, 30° to the south.
const panels = {
    east: 0,
    north: -Math.sin(Math.PI / 6),
    up: Math.cos(Math.PI / 6),
};

export function konyaDaylight(day: string): DayLight {
    const solar = solarDay(day);
    const light = hourlyMeans(solar, (sun) => irradiance(sun, panels));
    const brightest = Math.max(...light);
    return {
        place: "Konya",
        rise: solar.rise,
        set: solar.set,
        hours: light.flatMap((value, hour) =>
            value > 0
                ? [
                      {
                          hour,
                          weight: Math.max(
                              4,
                              Math.round((value / brightest) * 100),
                          ),
                      },
                  ]
                : [],
        ),
    };
}
