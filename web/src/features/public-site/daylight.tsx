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
    nextIsoDay,
    solarDay,
    sunAt,
    localTime,
    tilt,
} from "./solar";
import { skyState, solarRgba, type SolarPalette } from "./solar-palette";
import { landscape, type LandscapeSize } from "./landscape";
import { DayAxis } from "./day-axis";
import styles from "./home.module.css";

// 0 = auto, 1 = liveNight, 2 = opening, 3 = manual
type ClockState =
    readonly [0] | readonly [1] | readonly [2 | 3, string, number];

type SolarFrame = readonly [
    path: SolarDay,
    position: Sun,
    time: number,
    rotation: number,
    mountBlend: number,
    south: boolean,
    palette: SolarPalette,
];

const PREVIEW_NOON_MINUTE = 720;
const NIGHT_PREVIEW_ALTITUDE = -6;
const OPENING_DURATION_MS = 1700;
const OPENING_FRAME_INTERVAL_MS = 33;
const MOUNT_TRANSITION_MS = 320;

function firstOfSession() {
    try {
        if (sessionStorage.getItem("sunrise")) return false;
        sessionStorage.setItem("sunrise", "1");
        return true;
    } catch {
        return false;
    }
}

const easeOutCubic = (t: number) => 1 - (1 - Math.max(0, Math.min(1, t))) ** 3;

function publishFrame(root: HTMLElement, p: SolarPalette) {
    for (const [k, v] of [
        ["veil", solarRgba(p.veil)],
        ["ink", solarRgba(p.ink)],
        ["muted", solarRgba(p.muted)],
        ["accent", solarRgba(p.accent)],
        ["strip", solarRgba(p.stripBg)],
        ["strip-ink", solarRgba(p.stripInk)],
        ["strip-muted", solarRgba(p.stripMuted)],
        ["curve", solarRgba(p.stripCurve)],
        ["fill", solarRgba(p.stripCurve, 0.16)],
    ] as const) {
        root.style.setProperty("--solar-" + k, v);
    }
    root.dataset.sky = p._[0];
    root.dataset.polarity = p.polarity;
    root.dataset.solarReady = "";
}

function useMountBlend(tracker: boolean, visible: boolean): number {
    const target = tracker ? 1 : 0;
    const [blend, setBlend] = useState(target);
    const currentRef = useRef(target);

    useEffect(() => {
        if (Math.abs(currentRef.current - target) < 0.001) return;
        const mq = matchMedia("(prefers-reduced-motion: reduce)");
        if (!visible || mq.matches) {
            currentRef.current = target;
            const snap = requestAnimationFrame(() => setBlend(target));
            return () => cancelAnimationFrame(snap);
        }

        const from = currentRef.current;
        let start: number | null = null;
        let frameId = 0;
        let stopped = false;

        const finish = () => {
            if (stopped) return;
            stopped = true;
            cancelAnimationFrame(frameId);
            currentRef.current = target;
            setBlend(target);
        };
        const onReduce = () => {
            if (mq.matches) finish();
        };
        mq.addEventListener("change", onReduce);

        const step = (ts: number) => {
            if (stopped) return;
            if (mq.matches) {
                finish();
                return;
            }
            start ??= ts;
            const prog = Math.min(1, (ts - start) / MOUNT_TRANSITION_MS);
            const next = from + (target - from) * easeOutCubic(prog);
            currentRef.current = next;
            setBlend(next);
            if (prog < 1) frameId = requestAnimationFrame(step);
        };
        frameId = requestAnimationFrame(step);
        return () => {
            stopped = true;
            cancelAnimationFrame(frameId);
            mq.removeEventListener("change", onReduce);
        };
    }, [target, visible]);

    return blend;
}

function useSolarClock(
    place: Place,
    plant: string,
    now: number,
    canvasRef: React.RefObject<HTMLCanvasElement | null>,
) {
    const [clock, setClock] = useState<ClockState>([0]);
    const { date, minute: current } = localTime(place, now);
    const liveSun = useMemo(() => sunAt(place, now), [place, now]);
    const today = useMemo(() => solarDay(place, date), [date, place]);
    const tomorrowDate = useMemo(() => nextIsoDay(date), [date]);
    const tomorrow = useMemo(
        () => solarDay(place, tomorrowDate),
        [tomorrowDate, place],
    );

    const isNightNow = liveSun.altitude < NIGHT_PREVIEW_ALTITUDE;
    const previewDate = current <= today.rise ? date : tomorrowDate;
    const previewDay = previewDate === tomorrowDate ? tomorrow : today;
    const hasPreview = isNightNow && previewDay.samples.length > 0;

    const opening = useRef<number | null>(null);
    const detachOpening = useRef<(() => void) | null>(null);
    const played = useRef<string>(undefined);
    const awaitingSweep = useRef(false);

    function cancelOpening() {
        awaitingSweep.current = false;
        detachOpening.current?.();
        detachOpening.current = null;
        if (opening.current !== null) {
            cancelAnimationFrame(opening.current);
            opening.current = null;
        }
    }

    const fixed =
        (clock[0] === 2 || clock[0] === 3) && clock[1] >= date ? clock : null;
    const activeDate = fixed ? fixed[1] : hasPreview ? previewDate : date;

    function seek(minute: number | null) {
        played.current = plant;
        cancelOpening();
        if (minute === null) {
            setClock((prev) => (!hasPreview || prev[0] === 1 ? [0] : [1]));
            return;
        }
        setClock([3, activeDate, minute]);
    }

    function reset() {
        cancelOpening();
        setClock([0]);
    }

    useLayoutEffect(() => {
        if (played.current === plant) return;
        const el = canvasRef.current;
        if (!el) return;
        const rect = el.getBoundingClientRect();
        if (rect.bottom <= 0 || rect.top >= innerHeight) return;

        const first = played.current === undefined;
        played.current = plant;
        const motion = matchMedia("(prefers-reduced-motion: reduce)");
        if (motion.matches || (!plant && !(first && firstOfSession()))) return;

        const sweepDate = hasPreview ? previewDate : date;
        const sweepDay = sweepDate === tomorrowDate ? tomorrow : today;
        if (!sweepDay.samples.length) return;

        let cancelled = false;
        let start: number | null = null;
        let lastStep = -Infinity;
        const startY = scrollY;
        const endMin = hasPreview ? PREVIEW_NOON_MINUTE : current;
        const events = ["pointerdown", "keydown", "wheel"] as const;
        awaitingSweep.current = true;

        const detach = () => {
            awaitingSweep.current = false;
            for (const t of events) removeEventListener(t, stop);
            removeEventListener("scroll", onScroll);
            document.removeEventListener("visibilitychange", onVis);
            motion.removeEventListener("change", onMot);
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
            setClock((p) => (p[0] === 2 ? [0] : p));
        };
        const onScroll = () => {
            if (Math.abs(scrollY - startY) > 2) stop();
        };
        const onVis = () => {
            if (document.visibilityState !== "visible") stop();
        };
        const onMot = () => {
            if (motion.matches) stop();
        };
        for (const t of events)
            addEventListener(t, stop, { passive: true, once: true });
        addEventListener("scroll", onScroll, { passive: true });
        document.addEventListener("visibilitychange", onVis);
        motion.addEventListener("change", onMot);
        detachOpening.current = detach;

        function advance(t: number) {
            if (cancelled) return;
            awaitingSweep.current = false;
            start ??= t;
            const f = Math.max(0, (t - start) / OPENING_DURATION_MS);
            if (f >= 1) {
                cancelled = true;
                detach();
                opening.current = null;
                setClock([0]);
                return;
            }
            if (t - lastStep >= OPENING_FRAME_INTERVAL_MS) {
                lastStep = t;
                setClock([
                    2,
                    sweepDate,
                    Math.min(
                        1439,
                        Math.max(
                            0,
                            Math.round(
                                sweepDay.rise +
                                    (endMin - sweepDay.rise) * easeOutCubic(f),
                            ),
                        ),
                    ),
                ]);
            }
            opening.current = requestAnimationFrame(advance);
        }
        opening.current = requestAnimationFrame(advance);
        return stop;
    }, [
        canvasRef,
        current,
        date,
        tomorrowDate,
        hasPreview,
        previewDate,
        today,
        tomorrow,
        plant,
    ]);

    const day =
        activeDate === tomorrowDate
            ? tomorrow
            : activeDate === date
              ? today
              : solarDay(place, activeDate);
    const skyDay = clock[0] === 1 ? today : day;
    const minute = fixed
        ? fixed[2]
        : clock[0] === 1 || !hasPreview
          ? current
          : PREVIEW_NOON_MINUTE;
    const live = clock[0] === 1 || (!fixed && !hasPreview);
    const inPreview =
        hasPreview && (!fixed || fixed[0] === 2) && clock[0] !== 1;
    const sun = live ? liveSun : skyDay.at(minute);

    return [
        day,
        activeDate,
        sun,
        today,
        tomorrow,
        minute,
        current,
        live,
        hasPreview,
        inPreview,
        activeDate === tomorrowDate,
        seek,
        reset,
        awaitingSweep,
    ] as const;
}

function useAtomicSolarCanvas(
    canvas: React.RefObject<HTMLCanvasElement | null>,
    frame: SolarFrame,
    visible: boolean,
    awaitingSweep: React.RefObject<boolean>,
) {
    const sizeRef = useRef<LandscapeSize>({ width: 0, height: 0 });
    const committedSkyRef = useRef<string | null>(null);
    const commit = useEffectEvent(() => {
        if (awaitingSweep.current) return;
        const element = canvas.current;
        if (!element) return;
        const size = sizeRef.current;
        if (size.width <= 0 || size.height <= 0) return;
        if (!landscape(element, frame, size)) return;
        const root = element.closest<HTMLElement>('[data-page="home"]');
        if (root) publishFrame(root, frame[6]);
        committedSkyRef.current = frame[6]._[0];
    });

    useLayoutEffect(() => {
        if (visible || frame[6]._[0] !== committedSkyRef.current) commit();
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
        const onVis = () => {
            if (document.visibilityState === "visible") commit();
        };
        const onShow = () => commit();
        document.addEventListener("visibilitychange", onVis);
        addEventListener("pageshow", onShow);
        return () => {
            document.removeEventListener("visibilitychange", onVis);
            removeEventListener("pageshow", onShow);
        };
    }, []);
}

export function Daylight({
    d: [place, visitor, onPlace, plant, provErr, onRetryProv, tr, initial],
}: {
    d: readonly [
        Place,
        Place,
        (next: Place) => void,
        string,
        boolean,
        () => void,
        boolean,
        number,
    ];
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
        const onShow = (e: PageTransitionEvent) => {
            if (e.persisted) setNow(Date.now());
        };
        document.addEventListener("visibilitychange", reconcile);
        addEventListener("pageshow", onShow);
        return () => {
            document.removeEventListener("visibilitychange", reconcile);
            removeEventListener("pageshow", onShow);
        };
    }, []);

    useEffect(() => {
        if (!visible) return;
        const timer = setInterval(() => setNow(Date.now()), 15000);
        return () => clearInterval(timer);
    }, [visible]);

    const [
        day,
        dayDate,
        position,
        today,
        tomorrow,
        minute,
        liveMinute,
        live,
        isNightNow,
        inPreview,
        isTomorrow,
        seek,
        reset,
        awaitingSweep,
    ] = useSolarClock(place, plant, now, canvas);
    const mountBlend = useMountBlend(tracker, visible);

    const frame = useMemo<SolarFrame>(
        () => [
            day,
            position,
            minute,
            position.altitude > 0 ? tilt(position) / 60 : 0,
            mountBlend,
            place.latitude < 0,
            skyState(position.altitude),
        ],
        [day, position, minute, mountBlend, place.latitude],
    );

    useAtomicSolarCanvas(canvas, frame, visible, awaitingSweep);

    return (
        <>
            <canvas
                ref={canvas}
                className={styles.canvas}
                data-solar-canvas=""
                inert
            />
            <DayAxis
                ctx={[
                    tr,
                    place,
                    visitor,
                    (next) => {
                        onPlace(next);
                        reset();
                    },
                    Boolean(provErr),
                    onRetryProv,
                    day,
                    dayDate,
                    position,
                    today,
                    tomorrow,
                    minute,
                    liveMinute,
                    tracker,
                    setTracker,
                    seek,
                    live,
                    isNightNow,
                    inPreview,
                    isTomorrow,
                    place.zone === "Europe/Istanbul",
                ]}
            />
        </>
    );
}
