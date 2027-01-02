import type { SolarDay } from "@/features/public-site/solar";
import { skyAt, type Sky } from "../example-day";
import { stage, type Farm } from "./farm";
import { paintFarm } from "./paint";
import { moonAt, sunPath, type SunPath } from "./sun-path";

/**
 * The way from one minute to another for a share of the travelling time. Rows take time to turn:
 * where they swing round within minutes, the sun waits for them. Every pose stays a true one.
 */
function journey({ sunAt }: SolarDay, from: number, to: number) {
    const steps = Math.max(1, Math.ceil(Math.abs(to - from) / 3));
    const stride = (to - from) / steps;
    const lengths = [0];
    let tilt = sunAt(from).tilt;
    for (let step = 1; step <= steps; step++) {
        const next = sunAt(from + stride * step).tilt;
        lengths.push(
            lengths[step - 1]! + Math.abs(stride) + 155 * Math.abs(next - tilt),
        );
        tilt = next;
    }
    return (share: number) => {
        const length = lengths[steps]! * share;
        let step = 1;
        while (step < steps && lengths[step]! < length) step++;
        const before = lengths[step - 1]!;
        return (
            from +
            stride * (step - 1 + (length - before) / (lengths[step]! - before))
        );
    };
}

const smoothStep = (share: number) => share * share * (3 - 2 * share);

/**
 * Keeps the drawing at the minute it is told, and works only then. With `opens` the day runs from
 * sunrise to that minute when it first comes into view, unless the visitor wants less motion.
 */
export function moveField(
    canvas: HTMLCanvasElement,
    disc: SVGGElement,
    farm: Farm,
    opens: boolean,
    onSky: (sky: Sky) => void,
) {
    const ctx = canvas.getContext("2d");
    const still = matchMedia("(prefers-reduced-motion: reduce)");
    const lifetime = new AbortController();
    let day: SolarDay | undefined;
    let path: SunPath;
    let target = 0;
    let shown = Number.NaN;
    let density = 0;
    /** False while the last drawing leaves out what a moving field does not show. */
    let rested = false;
    let sky: Sky | undefined;
    let width = 0;
    let visible = false;
    let opened = !opens;
    let following = false;
    let frame = 0;

    const ready = () => day && visible && width > 0 && !document.hidden;

    function draw(minute: number, moving = false) {
        if (!ctx || !day || !ready()) return;
        const next = (width / stage.width) * devicePixelRatio;
        const nextSky = skyAt(day, minute);
        const night = nextSky === "night";
        const painted = density === next && (moving || rested);
        const same = shown === minute || (night && sky === "night");
        shown = minute;
        if (painted && same) return;
        density = next;
        rested = !moving;
        const [x, y] = night ? moonAt : path.pointAt(minute);
        disc.setAttribute("transform", `translate(${x} ${y})`);
        const fine = rested && width >= 500;
        paintFarm(ctx, farm, day.sunAt(minute), { night, fine, density });
        if (sky !== nextSky) onSky(nextSky);
        sky = nextSky;
    }
    function stop() {
        cancelAnimationFrame(frame);
        frame = 0;
    }
    function follow() {
        frame ||= requestAnimationFrame(() => {
            frame = 0;
            draw(target, following);
        });
    }
    function travel(duration: number) {
        if (!day) return;
        const { rise, set } = day;
        const inDay = (minute: number) =>
            Math.max(rise - 1, Math.min(set + 1, minute));
        const at = journey(day, inDay(shown), inDay(target));
        let start: number | undefined;
        frame = requestAnimationFrame(function step(now) {
            start ??= now;
            const share = (now - start) / duration;
            frame = share < 1 ? requestAnimationFrame(step) : 0;
            if (share < 1) draw(at(smoothStep(share)), true);
            else draw(target);
        });
    }
    /** Ends a journey at once: out of view, in another size or for a visitor who wants it still. */
    function settle() {
        stop();
        following = false;
        if (!day || !ready()) return;
        const daylight = target > day.rise && target <= day.set;
        const opening = !opened && !still.matches && daylight;
        opened = true;
        if (!opening) return draw(target);
        draw(day.rise, true);
        travel(Math.min(1680, 1000 + (target - day.rise) * 1.45));
    }

    const size = new ResizeObserver(([entry]) => {
        if (Math.abs(width - entry!.contentRect.width) < 0.01) return;
        width = entry!.contentRect.width;
        settle();
    });
    size.observe(canvas);
    const view = new IntersectionObserver(([entry]) => {
        if (visible === entry!.isIntersecting) return;
        visible = entry!.isIntersecting;
        settle();
    });
    view.observe(canvas);
    const { signal } = lifetime;
    document.addEventListener("visibilitychange", settle, { signal });
    still.addEventListener("change", settle, { signal });

    return {
        /** `smooth`: travel there; otherwise follow a drag. */
        show(solar: SolarDay, minute: number, smooth: boolean) {
            const dragged = following;
            const newDay = day !== solar;
            if (newDay) {
                day = solar;
                path = sunPath(solar);
                shown = Number.NaN;
                sky = undefined;
            }
            target = minute;
            following = !smooth;
            if (!dragged || smooth) stop();
            if (!ready()) return;
            if (following) return follow();
            const dark = skyAt(solar, minute) === "night" && sky === "night";
            const near = shown === target || dark;
            if (newDay || dragged || near || still.matches) return draw(target);
            travel(Math.min(940, 205 + Math.abs(target - shown) * 1.45));
        },
        unmount() {
            stop();
            lifetime.abort();
            view.disconnect();
            size.disconnect();
        },
    };
}
