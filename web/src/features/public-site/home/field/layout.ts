import type { SolarDay } from "@/features/public-site/solar";

/** The picture's own units; every layer shares them. */
export const stage = { width: 1000, height: 648 };
const plot = { width: 714, height: 392 };

type Panel = {
    x: number;
    y: number;
    /** One of three blue pictures, or the silver one. */
    face: 0 | 1 | 2 | 3;
};
export type Layout = {
    columns: number;
    rows: number;
    panels: readonly Panel[];
    /** The silver panel the label points to. */
    pinned: Panel | null;
};

/** One panel for each plant, as many silver ones as plants where the model was not closer. */
export function layoutOf(plants: number, closer: number): Layout {
    const columns = Math.ceil(Math.sqrt(plants));
    const rows = Math.ceil(plants / columns);
    const pin = Math.floor(rows / 3) * columns + Math.max(0, columns - 2);
    const panels = Array.from({ length: plants }, (_, index): Panel => {
        const row = Math.floor(index / columns);
        const inset = row === rows - 1 ? (rows * columns - plants) / 2 : 0;
        const column = (index % columns) + inset;
        const u = ((column + 0.5) * plot.width) / columns - 51;
        const v = ((row + 0.5) * plot.height) / rows - 28;
        const rank =
            index === pin ? plants - 1 : index === plants - 1 ? pin : index;
        const shade = Math.floor(5 * column + 4 * row + 2 * row * column) % 3;
        return {
            x: 74 + u + v * 0.425,
            y: 256 - u * 0.17 + v,
            face: rank < closer ? (shade as 0 | 1 | 2) : 3,
        };
    });
    return {
        columns,
        rows,
        panels,
        pinned: closer < plants ? (panels[pin] ?? null) : null,
    };
}

const path = { left: 64, width: 872, horizon: 102, height: 73 };

/** Where the sun stands in the picture at a minute of the day. */
export function sunPoint({ rise, set, sunAt }: SolarDay, minute: number) {
    const noon = sunAt((rise + set) / 2).alt;
    return {
        x: path.left + (path.width * (minute - rise)) / (set - rise),
        y: path.horizon - (path.height * Math.max(0, sunAt(minute).alt)) / noon,
    };
}

export function sunPath(day: SolarDay) {
    return Array.from({ length: 65 }, (_, index) => {
        const { x, y } = sunPoint(
            day,
            day.rise + ((day.set - day.rise) * index) / 64,
        );
        return `${Math.round(x)} ${Math.round(y)}`;
    }).join(" ");
}

/** The minute whose sun stands above a place, as a share of the picture's width. */
export function minuteAt({ rise, set }: SolarDay, share: number) {
    const minute =
        rise + ((share * stage.width - path.left) * (set - rise)) / path.width;
    return Math.round(Math.min(1439, Math.max(0, minute)));
}
