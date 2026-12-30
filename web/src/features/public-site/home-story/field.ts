import { drawSun, landscape } from "../landscape";
import { konya } from "../places";
import { solarDay, tilt } from "../solar";
import { skyState } from "../solar-palette";

export function paintField(
    field: HTMLCanvasElement,
    sun: HTMLCanvasElement,
    date: string,
) {
    const day = solarDay(konya, date);
    const noon = day.at(12 * 60);
    const disk = sun.getContext("2d");
    if (disk) {
        disk.setTransform(1, 0, 0, 1, 90, 90);
        disk.clearRect(-90, -90, 180, 180);
        drawSun(disk, 57);
    }
    const observer = new ResizeObserver(([entry]) => {
        if (!entry?.contentRect.width) return;
        landscape(
            field,
            [
                day,
                noon,
                12 * 60,
                tilt(noon) / 60,
                1,
                false,
                skyState(noon.altitude),
            ],
            entry.contentRect,
            "field",
        );
    });
    observer.observe(field);
    return () => observer.disconnect();
}
