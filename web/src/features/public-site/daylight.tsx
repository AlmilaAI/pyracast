import {
    useEffect,
    useEffectEvent,
    useLayoutEffect,
    useMemo,
    useRef,
    useState,
} from "react";
import {
    type Place,
    type SolarDay,
    type Sun,
    solarDay,
    localTime,
    tilt,
} from "./solar";
import { skyState, solarRgba, type SolarPalette } from "./solar-palette";
import { landscape, type LandscapeSize } from "./landscape";
import { DayAxis } from "./day-axis";
import styles from "./home.module.css";

type Clock = { kind: "live" } | { kind: "opening" | "manual"; minute: number };

type SolarFrame = Readonly<{
    path: SolarDay;
    position: Sun;
    time: number;
    rotation: number;
    palette: SolarPalette;
}>;

const OPENING_DURATION_MS = 2100;
const OPENING_FRAME_INTERVAL_MS = 33;

function firstOfSession() {
    try {
        if (sessionStorage.getItem("sunrise")) return false;
        sessionStorage.setItem("sunrise", "1");
        return true;
    } catch {
        return false;
    }
}

function publishFrame(root: HTMLElement, frame: SolarFrame) {
    const p = frame.palette;
    root.style.setProperty("--solar-sky", solarRgba(p.skyTop));
    root.style.setProperty("--solar-ink", solarRgba(p.ink));
    root.style.setProperty("--solar-muted", solarRgba(p.muted));
    root.style.setProperty("--solar-accent", solarRgba(p.accent));
    root.style.setProperty("--solar-strip", solarRgba(p.stripBg));
    root.style.setProperty("--solar-curve", solarRgba(p.stripCurve));
    root.style.setProperty(
        "--solar-fill",
        solarRgba(p.stripFill, p.stripFillAlpha),
    );
    root.dataset.sky = p.phase;
    root.dataset.solarReady = "";
}

function useSolarClock(
    place: Place,
    plant: string,
    now: number,
    visible: boolean,
) {
    const [clock, setClock] = useState<Clock>({ kind: "live" });
    const { date, minute: current } = localTime(place, now);
    const day = useMemo(() => solarDay(place, date), [date, place]);
    const opening = useRef<number | null>(null);
    const detachOpening = useRef<(() => void) | null>(null);
    const played = useRef<string>(undefined);
    function seek(minute: number | null) {
        played.current = plant;
        detachOpening.current?.();
        detachOpening.current = null;
        if (opening.current !== null) {
            cancelAnimationFrame(opening.current);
            opening.current = null;
        }
        setClock(
            minute === null ? { kind: "live" } : { kind: "manual", minute },
        );
    }
    const tomorrow = useMemo(
        () =>
            solarDay(
                place,
                new Date(Date.parse(date) + 86400000)
                    .toISOString()
                    .slice(0, 10),
            ),
        [date, place],
    );
    const night = current < day.rise || current > day.set;
    const preview = night ? tomorrow : day;
    useEffect(() => {
        if (!visible || played.current === plant) return;
        const first = played.current === undefined;
        played.current = plant;
        if (matchMedia("(prefers-reduced-motion: reduce)").matches) return;
        if (!plant && !(first && firstOfSession())) return;

        let cancelled = false;
        let start: number | null = null;
        let lastStep = -Infinity;
        const startScrollY = window.scrollY;
        const end = night ? preview.set + 35 : current;
        const events = ["pointerdown", "keydown", "wheel"] as const;
        const motion = matchMedia("(prefers-reduced-motion: reduce)");

        const detach = () => {
            for (const type of events) window.removeEventListener(type, stop);
            window.removeEventListener("scroll", onScroll);
            document.removeEventListener("visibilitychange", onVisibility);
            motion.removeEventListener("change", onMotion);
            if (detachOpening.current === detach) detachOpening.current = null;
        };
        const stop = () => {
            if (cancelled) return;
            cancelled = true;
            detach();
            if (opening.current !== null) {
                cancelAnimationFrame(opening.current);
                opening.current = null;
            }
            setClock((previous) =>
                previous.kind === "opening" ? { kind: "live" } : previous,
            );
        };
        const onScroll = () => {
            if (Math.abs(window.scrollY - startScrollY) > 2) stop();
        };
        const onVisibility = () => {
            if (document.visibilityState !== "visible") stop();
        };
        const onMotion = () => {
            if (motion.matches) stop();
        };
        for (const type of events)
            window.addEventListener(type, stop, { passive: true, once: true });
        window.addEventListener("scroll", onScroll, { passive: true });
        document.addEventListener("visibilitychange", onVisibility);
        motion.addEventListener("change", onMotion);
        detachOpening.current = detach;

        function advance(t: number) {
            if (cancelled) return;
            if (start === null) start = t;
            const fraction = Math.max(0, (t - start) / OPENING_DURATION_MS);
            if (fraction >= 1) {
                cancelled = true;
                detach();
                opening.current = null;
                setClock({ kind: "live" });
                return;
            }
            if (t - lastStep >= OPENING_FRAME_INTERVAL_MS) {
                lastStep = t;
                setClock({
                    kind: "opening",
                    minute: Math.min(
                        1439,
                        Math.round(
                            preview.rise + (end - preview.rise) * fraction,
                        ),
                    ),
                });
            }
            opening.current = requestAnimationFrame(advance);
        }
        opening.current = requestAnimationFrame(advance);
        return stop;
    }, [visible, current, night, preview, plant]);
    return {
        day: clock.kind === "opening" ? preview : day,
        today: day,
        tomorrow,
        minute: clock.kind === "live" ? current : clock.minute,
        liveMinute: current,
        live: clock.kind === "live",
        seek,
    };
}

function useAtomicSolarCanvas(
    canvas: React.RefObject<HTMLCanvasElement | null>,
    frame: SolarFrame,
    visible: boolean,
) {
    const sizeRef = useRef<LandscapeSize>({ width: 0, height: 0 });
    const committedSkyRef = useRef<string | null>(null);
    const commit = useEffectEvent(() => {
        const element = canvas.current;
        if (!element) return;
        const size = sizeRef.current;
        if (size.width <= 0 || size.height <= 0) return;
        const painted = landscape(element, frame, size);
        if (!painted) return;
        const root = element.closest<HTMLElement>('[data-page="home"]');
        if (root) publishFrame(root, frame);
        committedSkyRef.current = frame.palette.phase;
    });

    useLayoutEffect(() => {
        if (visible || frame.palette.phase !== committedSkyRef.current)
            commit();
    }, [frame, visible]);

    useEffect(() => {
        const element = canvas.current;
        if (!element) return;
        const observer = new ResizeObserver(([entry]) => {
            if (!entry) return;
            sizeRef.current = {
                width: entry.contentRect.width,
                height: entry.contentRect.height,
            };
            commit();
        });
        observer.observe(element);
        return () => observer.disconnect();
    }, [canvas]);

    useEffect(() => {
        const onVisibility = () => {
            if (document.visibilityState === "visible") commit();
        };
        const onPageShow = () => commit();
        document.addEventListener("visibilitychange", onVisibility);
        window.addEventListener("pageshow", onPageShow);
        return () => {
            document.removeEventListener("visibilitychange", onVisibility);
            window.removeEventListener("pageshow", onPageShow);
        };
    }, []);
}

export function Daylight({
    place,
    plant,
    tr,
    initial,
}: {
    place: Place;
    plant: string;
    tr: boolean;
    initial: number;
}) {
    const canvas = useRef<HTMLCanvasElement>(null);
    const [tracker, setTracker] = useState(false);
    const [now, setNow] = useState(initial);
    const [visible, show] = useState(false);

    useEffect(() => {
        const element = canvas.current;
        if (!element) return;
        const observer = new IntersectionObserver(([entry]) => {
            if (!entry) return;
            setNow(Date.now());
            show(entry.isIntersecting);
        });
        observer.observe(element);
        return () => observer.disconnect();
    }, []);

    useEffect(() => {
        const reconcile = () => {
            if (document.visibilityState === "visible") setNow(Date.now());
        };
        const onPageShow = (event: PageTransitionEvent) => {
            if (event.persisted) setNow(Date.now());
        };
        document.addEventListener("visibilitychange", reconcile);
        window.addEventListener("pageshow", onPageShow);
        return () => {
            document.removeEventListener("visibilitychange", reconcile);
            window.removeEventListener("pageshow", onPageShow);
        };
    }, []);

    useEffect(() => {
        if (!visible) return;
        const timer = setInterval(() => setNow(Date.now()), 15000);
        return () => clearInterval(timer);
    }, [visible]);

    const clock = useSolarClock(place, plant, now, visible);
    const frame = useMemo<SolarFrame>(() => {
        const position = clock.day.at(clock.minute);
        return {
            path: clock.day,
            position,
            time: clock.minute,
            rotation:
                tracker && position.altitude > 0 ? tilt(position) / 60 : 0,
            palette: skyState(position.altitude),
        };
    }, [clock.day, clock.minute, tracker]);

    useAtomicSolarCanvas(canvas, frame, visible);

    return (
        <>
            <canvas
                ref={canvas}
                className={styles.canvas}
                data-solar-canvas=""
                aria-hidden="true"
            />
            <DayAxis
                tr={tr}
                {...clock}
                place={place.name}
                turkey={place.zone === "Europe/Istanbul"}
                tracker={tracker}
                setTracker={setTracker}
            />
        </>
    );
}
