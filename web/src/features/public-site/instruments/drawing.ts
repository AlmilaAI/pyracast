type Extent = readonly [number, number];
export type Point = readonly [number, number];

export function linearScale([min, max]: Extent, [start, end]: Extent) {
    if (min === max) return () => (start + end) / 2;
    return (value: number) =>
        start + ((value - min) / (max - min)) * (end - start);
}

export function svgPoints(points: readonly Point[]) {
    return points.map(([x, y]) => `${x},${y}`).join(" ");
}

export function linePath(points: readonly Point[]) {
    return points.length ? `M${svgPoints(points)}` : "";
}
