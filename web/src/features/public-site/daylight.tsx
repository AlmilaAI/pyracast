import { useEffect, useEffectEvent, useMemo, useRef, useState } from "react";
import { type Place, type SolarDay, solarDay, localTime, tilt } from "./solar";
import { landscape } from "./landscape";
import { DayAxis } from "./day-axis";
import styles from "./home.module.css";

type Clock = { kind: "live" } | { kind: "opening" | "manual"; minute: number };

function firstOfSession() {
    try {
        if (sessionStorage.getItem("sunrise")) return false;
        sessionStorage.setItem("sunrise", "1");
        return true;
    } catch {
        return false;
    }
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
    function seek(minute: number | null) {
        if (opening.current !== null) cancelAnimationFrame(opening.current);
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
    const played = useRef<string>(undefined);
    useEffect(() => {
        if (!visible || played.current === plant) return;
        const first = played.current === undefined;
        played.current = plant;
        if (matchMedia("(prefers-reduced-motion: reduce)").matches) return;
        if (!plant && !(first && firstOfSession())) return;
        const start = performance.now();
        const end = night ? preview.set + 35 : current;
        function advance(t: number) {
            const fraction = Math.max(0, (t - start) / 2100);
            if (fraction >= 1) {
                setClock({ kind: "live" });
                return;
            }
            setClock({
                kind: "opening",
                minute: Math.min(
                    1439,
                    Math.round(preview.rise + (end - preview.rise) * fraction),
                ),
            });
            opening.current = requestAnimationFrame(advance);
        }
        opening.current = requestAnimationFrame(advance);
        return () => {
            if (opening.current !== null) cancelAnimationFrame(opening.current);
            setClock((previous) =>
                previous.kind === "opening" ? { kind: "live" } : previous,
            );
        };
    }, [visible, current, night, preview, plant]);
    return {
        day: clock.kind === "opening" ? preview : day,
        today: day,
        tomorrow,
        minute: clock.kind === "live" ? current : clock.minute,
        live: clock.kind === "live",
        seek,
    };
}

function useLandscape(
    canvas: React.RefObject<HTMLCanvasElement | null>,
    day: SolarDay,
    minute: number,
    tracker: boolean,
    visible: boolean,
) {
    const sun = useMemo(() => day.at(minute), [day, minute]);
    const targetNight = sun.altitude < -5;
    const [paintedNight, setPaintedNight] = useState(targetNight);
    const paintedNightRef = useRef(targetNight);
    const redraw = useEffectEvent(() => {
        const element = canvas.current;
        if (!element) return;
        const painted = landscape(element, {
            path: day,
            position: sun,
            time: minute,
            rotation: tracker && sun.altitude > 0 ? tilt(sun) / 60 : 0,
        });
        if (!painted) return;
        paintedNightRef.current = targetNight;
        setPaintedNight(targetNight);
    });
    useEffect(() => {
        if (visible || targetNight !== paintedNightRef.current) redraw();
    }, [day, minute, tracker, visible, targetNight]);
    useEffect(() => {
        const element = canvas.current;
        if (!element) return;
        const observer = new ResizeObserver(() => redraw());
        observer.observe(element);
        return () => observer.disconnect();
    }, [canvas]);
    useEffect(() => {
        const onVisibility = () => {
            if (document.visibilityState === "visible") redraw();
        };
        document.addEventListener("visibilitychange", onVisibility);
        return () =>
            document.removeEventListener("visibilitychange", onVisibility);
    }, []);
    return paintedNight;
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
        const observer = new IntersectionObserver(([entry]) => {
            setNow(Date.now());
            show(entry!.isIntersecting);
        });
        observer.observe(canvas.current!);
        return () => observer.disconnect();
    }, []);
    useEffect(() => {
        const onVisibility = () => {
            if (document.visibilityState === "visible") setNow(Date.now());
        };
        document.addEventListener("visibilitychange", onVisibility);
        return () =>
            document.removeEventListener("visibilitychange", onVisibility);
    }, []);
    useEffect(() => {
        if (!visible) return;
        const timer = setInterval(() => setNow(Date.now()), 15000);
        return () => clearInterval(timer);
    }, [visible]);
    const clock = useSolarClock(place, plant, now, visible);
    const night = useLandscape(
        canvas,
        clock.day,
        clock.minute,
        tracker,
        visible,
    );
    return (
        <>
            <canvas
                ref={canvas}
                className={styles.canvas}
                data-night={night}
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
