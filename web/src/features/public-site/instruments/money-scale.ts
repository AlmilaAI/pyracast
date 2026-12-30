const steps = [1, 2, 3, 6];

// Ready cases share the scale `ready`, so their bars compare. A larger amount
// takes the next step of 1, 2, 3 or 6 times a power of ten.
export function scaleTop(highest: number, ready: number): number {
    if (highest <= ready) return ready;
    const decade = 10 ** Math.floor(Math.log10(highest));
    return decade * (steps.find((step) => step * decade >= highest) ?? 10);
}

export function share(amount: number, top: number): number {
    return Math.min(1, Math.max(0, amount / top));
}

export function priceHandle(low: number, high: number) {
    const width = high - low;
    return {
        range: [low, high] as const,
        step: [25, 10, 5, 1].find((step) => width % step === 0) ?? width / 100,
    };
}
