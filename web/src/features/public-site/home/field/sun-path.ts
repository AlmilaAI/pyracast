import type { SolarDay } from "@/features/public-site/solar";
import { stage, type Point } from "./farm";

const path = { middle: 500, reach: 457, horizon: 106, height: 71 };
// The sun moves slower near the ends of its line, as an arc does seen from the side.
const bend = 1.4;

/** Where the moon stands all night. */
export const moonAt: Point = [500, 54];

/** The sun's way over the picture on one day, and the minute back from a place in it. */
export function sunPath({ rise, set, sunAt }: SolarDay) {
    const dawn = sunAt(rise).hourAngle;
    const dusk = sunAt(set).hourAngle;
    const noon = rise - ((set - rise) * dawn) / (dusk - dawn);
    const highest = sunAt(noon).alt;
    function pointAt(minute: number): Point {
        const { alt, hourAngle } = sunAt(minute);
        const half = hourAngle / (hourAngle < 0 ? -dawn : dusk);
        return [
            path.middle + (path.reach * Math.sin(bend * half)) / Math.sin(bend),
            path.horizon - (path.height * Math.max(0, alt)) / highest,
        ];
    }
    return {
        pointAt,
        /** `share`: how far to the right in the picture's width, from 0 to 1. */
        minuteAt(share: number) {
            const across = (share * stage.width - path.middle) / path.reach;
            const half =
                Math.asin(Math.min(1, Math.max(-1, across)) * Math.sin(bend)) /
                bend;
            return noon + half * (half < 0 ? noon - rise : set - noon);
        },
        line: Array.from({ length: 65 }, (_, index) =>
            pointAt(rise + ((set - rise) * index) / 64)
                .map(Math.round)
                .join(" "),
        ).join(" "),
    };
}
export type SunPath = ReturnType<typeof sunPath>;
