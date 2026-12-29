import { useId, useMemo, useRef, useState } from "react";
import { SettleWash, useSettleWash } from "./settle-wash";
import {
    clock,
    annualTrackerGain,
    nextIsoDay,
    type Place,
    type SolarDay,
    type Sun,
} from "./solar";
import { ClockDigits } from "./instruments/clock-digits";
import { DragRange, type CommitSource } from "./instruments/drag-range";
import { linearScale, svgPoints } from "./instruments/drawing";
import styles from "./home.module.css";

const timelineScale = linearScale([0, 1440], [0, 100]);
const outputScale = linearScale([0, 10], [100, 0]);
const MARKET_GATES = [750, 930] as const;

function softSnapGate(minute: number, turkey: boolean): number {
    if (!turkey) return minute;
    for (const gate of MARKET_GATES) {
        if (Math.abs(minute - gate) <= 6) return gate;
    }
    return minute;
}

const isDarkHourAt = (d: SolarDay, m: number, sun?: Sun) =>
    !d.daylight[Math.floor(m / 60)] && (sun ?? d.at(m)).altitude <= 0;

const fmtNum = (v: number, d: number, tr: boolean) =>
    v.toLocaleString(tr ? "tr" : "en", {
        minimumFractionDigits: d,
        maximumFractionDigits: d,
    });

const fmtDayMonth = (iso: string, tr: boolean) =>
    new Intl.DateTimeFormat(tr ? "tr-TR" : "en-GB", {
        day: "numeric",
        month: "long",
        timeZone: "UTC",
    }).format(new Date(`${iso}T00:00:00Z`));

function dayLabel(tomorrow: boolean, tr: boolean) {
    return tomorrow ? (tr ? "Yarın" : "Tomorrow") : tr ? "Bugün" : "Today";
}

function physicsReadout(
    tr: boolean,
    tracker: boolean,
    eq: string,
    day: SolarDay,
    sun: Sun,
    minute: number,
    dark: boolean,
    annualGain: number,
): string {
    if (!day.samples.length)
        return tr
            ? "Güneş gün boyu ufkun altında kaldığı için üretim yok."
            : "The sun stays below the horizon all day, so there is no output.";
    const fixed = tr ? `30° ${eq} sabit panel` : `Panels fixed at 30° ${eq}`;
    const hour = day.hours[Math.floor(minute / 60)]!;
    const diff = Math.round(hour.tracker * 100) - Math.round(hour.fixed * 100);
    if (day.total.fixed > day.total.tracker && (dark || diff < 0)) {
        const high = Math.round(day.high);
        return tr
            ? `Güneşin en yüksek açısı ${high}°. Açık havada günlük toplamda ${fixed}, yılda %${annualGain} farkla takipçi önde.`
            : `The sun peaks at ${high}°. In clear skies, fixed panels lead for the day and trackers yield about ${annualGain}% more per year.`;
    }
    if (dark) {
        if (tracker)
            return tr
                ? "Takipçi gece yatay durur. Gündüz güneşe dönerek sabah ve akşam üretimini artırır."
                : "Trackers lie flat at night and turn with the sun to capture more morning and evening light.";
        return tr
            ? `${fixed} gün boyu aynı açıda kalır. Takipçi sabah ve akşam daha çok ışık alır.`
            : `${fixed} stay at the same angle. Trackers catch more morning and evening light.`;
    }
    if (sun.altitude <= 0)
        return tr
            ? "Güneş ufkun altında. Bu saatin üretimi gün ışığı olan bölümünden gelir."
            : "The sun is below the horizon. This hour’s output comes from its daylit part.";

    if (!diff)
        return tr
            ? "Bu saatte sabit panel ile takipçinin üretimi birbirine yakın."
            : "Fixed and tracking panels produce about the same this hour.";
    const ahead = tracker ? diff > 0 : diff < 0;
    if (tr)
        return tracker
            ? `${fixed}e göre takipçi bu saatte daha ${ahead ? "fazla" : "az"} üretir.`
            : `Takipçiye göre ${fixed} bu saatte daha ${ahead ? "fazla" : "az"} üretir.`;
    return tracker
        ? `Trackers produce ${ahead ? "more" : "less"} this hour than panels fixed at 30° ${eq}.`
        : `${fixed} produce ${ahead ? "more" : "less"} this hour than trackers.`;
}

function useReading(
    tr: boolean,
    place: Place,
    day: SolarDay,
    dayDate: string,
    sun: Sun,
    tomorrow: SolarDay,
    minute: number,
    tracker: boolean,
    night: boolean,
    live: boolean,
    scrubbingTomorrow: boolean,
) {
    const mode: "tracker" | "fixed" = tracker ? "tracker" : "fixed";
    const altMode = tracker ? "fixed" : "tracker";
    const south = place.latitude < 0;
    const dark = isDarkHourAt(day, minute, sun);
    const totalDay = (at: number) => (at >= 720 ? tomorrow : day);
    const shownDay = dark ? totalDay(minute) : day;
    const shownDate = shownDay === day ? dayDate : nextIsoDay(dayDate);
    const year = Number(shownDate.slice(0, 4));
    const gain = useMemo(() => annualTrackerGain(place, year), [place, year]);

    function readingFor(at: number, mount = mode, position?: Sun) {
        if (isDarkHourAt(day, at, position)) {
            const ref = totalDay(at);
            const prefix = dayLabel(ref === tomorrow, tr);
            return `${prefix} ${tr ? "toplam" : "total"} ${fmtNum(ref.total[mount], 1, tr)} MWh`;
        }
        return fmtNum(day.hours[Math.floor(at / 60)]![mount], 2, tr) + " MWh";
    }
    const reading = readingFor(minute, mode, sun);

    const h = Math.floor(minute / 60);
    const time = clock(minute);
    const hourWindow = `${clock(h * 60)}–${clock((h + 1) * 60)}`;
    const ex = tr ? "örnek 10 MW" : "10 MW example";
    const previewPrefix = dayLabel(day === tomorrow, tr);
    const dateLabel = useMemo(
        () => fmtDayMonth(shownDate, tr),
        [shownDate, tr],
    );
    const total = fmtNum(day.total[mode], 1, tr);
    const wideSummary =
        `${dateLabel} · ${ex}, ` +
        (night && !dark
            ? tr
                ? `açık havada ${total} MWh`
                : `${total} MWh in clear sky`
            : tr
              ? "açık hava"
              : "clear sky");
    const narrowSummary =
        dark || scrubbingTomorrow
            ? `${live ? "10 MW" : previewPrefix} · ${time}`
            : `${previewPrefix} · ${ex}`;
    const equatorWord = south
        ? tr
            ? "kuzey"
            : "north"
        : tr
          ? "güney"
          : "south";
    const physicsLine = physicsReadout(
        tr,
        tracker,
        equatorWord,
        shownDay,
        sun,
        minute,
        dark,
        gain,
    );

    return {
        mode,
        altMode,
        dark,
        reading,
        readingFor,
        time,
        hourWindow,
        previewPrefix,
        wideSummary,
        narrowSummary,
        equatorWord,
        physicsLine,
    } as const;
}

type Picker =
    | "loading"
    | "failed"
    | { component: typeof import("./city-picker").CityPicker }
    | null;

type DayAxisCtx = readonly [
    tr: boolean,
    place: Place,
    visitor: Place,
    onPlace: (next: Place) => void,
    provErr: boolean,
    onRetryProv: (() => void) | undefined,
    day: SolarDay,
    dayDate: string,
    sun: Sun,
    tomorrow: SolarDay,
    minute: number,
    nowMin: number,
    tracker: boolean,
    setTracker: (value: boolean) => void,
    seek: (value: number | null) => void,
    live: boolean,
    night: boolean,
    preview: boolean,
    isTomorrow: boolean,
    turkey: boolean,
];

export function DayAxis({ ctx }: { ctx: DayAxisCtx }) {
    const [
        tr,
        place,
        visitor,
        onPlace,
        provErr,
        onRetryProv,
        day,
        dayDate,
        sun,
        tomorrow,
        minute,
        nowMin,
        tracker,
        setTracker,
        seek,
        live,
        night,
        preview,
        isTomorrow,
        turkey,
    ] = ctx;

    const [picker, setPicker] = useState<Picker>(null);
    const CityPicker =
        typeof picker === "object" ? picker?.component : undefined;
    function togglePicker() {
        if (picker && picker !== "failed") {
            setPicker(null);
            return;
        }
        setPicker("loading");
        void import("./city-picker").then(
            (module) =>
                setPicker((p) =>
                    p === "loading" ? { component: module.CityPicker } : p,
                ),
            () => setPicker((p) => (p === "loading" ? "failed" : p)),
        );
    }
    const pickerId = useId();
    const triggerRef = useRef<HTMLButtonElement>(null);

    const scrubbingTomorrow = isTomorrow && !live && !preview;
    const {
        mode,
        altMode,
        dark,
        reading,
        readingFor,
        time,
        hourWindow,
        previewPrefix,
        wideSummary,
        narrowSummary,
        equatorWord,
        physicsLine,
    } = useReading(
        tr,
        place,
        day,
        dayDate,
        sun,
        tomorrow,
        minute,
        tracker,
        night,
        live,
        scrubbingTomorrow,
    );
    const showPreviewTime = preview || scrubbingTomorrow;
    const dragBaselineRef = useRef<string | null>(null);
    const { wash, trigger, clear, cancel } = useSettleWash();
    function triggerWash(nextReading: string, previous: string) {
        dragBaselineRef.current = null;
        if (nextReading !== previous) trigger();
    }

    const percent = (value: number) => timelineScale(value) + "%";
    const curves = useMemo(() => {
        const points = (mount: "fixed" | "tracker") =>
            svgPoints(
                day.curve.map((v, i) => [
                    i * 5,
                    Number(outputScale(v[mount]).toFixed(1)),
                ]),
            );
        return { fixed: points("fixed"), tracker: points("tracker") };
    }, [day]);

    const marks = turkey
        ? ([
              [750, "12:30 " + (tr ? "teklif" : "bid")],
              [930, "15:30 " + (tr ? "KGÜP" : "schedule")],
          ] as const)
        : [];
    const hasSunTimes = day.rise > 0 && day.set < 1439;

    function handleCommit(value: number, via: CommitSource) {
        const snapped = via === "pointer" ? softSnapGate(value, turkey) : value;
        if (snapped !== value) seek(snapped);
        triggerWash(readingFor(snapped), dragBaselineRef.current ?? reading);
    }

    return (
        <div className={styles.bar} data-solar-strip="" data-nosnippet="">
            <div className={styles.row}>
                <div className={styles.rd}>
                    <button
                        ref={triggerRef}
                        type="button"
                        data-place=""
                        aria-expanded={!!CityPicker}
                        aria-busy={picker === "loading"}
                        aria-controls={CityPicker ? pickerId : undefined}
                        onClick={togglePicker}
                        onBlur={() => {
                            if (picker === "loading") setPicker(null);
                        }}
                    >
                        <span>
                            {picker === "failed"
                                ? tr
                                    ? "Tekrar dene"
                                    : "Retry"
                                : place.name}
                        </span>
                        <span aria-hidden="true">▾</span>
                    </button>
                    {provErr && onRetryProv && (
                        <button
                            type="button"
                            data-retry-place=""
                            onClick={onRetryProv}
                        >
                            {tr ? "Tekrar dene" : "Retry"}
                        </button>
                    )}
                    {showPreviewTime ? (
                        <b data-tag="">
                            {previewPrefix} · {time}
                        </b>
                    ) : (
                        <ClockDigits value={time} />
                    )}
                    <button
                        type="button"
                        data-live=""
                        data-moon={night ? "" : undefined}
                        aria-pressed={live}
                        onClick={() => {
                            const nextTarget = readingFor(
                                night && live ? 720 : nowMin,
                            );
                            seek(null);
                            triggerWash(nextTarget, reading);
                        }}
                    >
                        {tr ? "Şimdi" : "Now"}
                        {night && <span data-wide=""> {clock(nowMin)}</span>}
                        {night && <span aria-hidden="true"> ☾</span>}
                    </button>
                </div>
                {CityPicker && (
                    <CityPicker
                        p={[
                            pickerId,
                            tr,
                            place,
                            visitor,
                            triggerRef,
                            (next) => {
                                onPlace(next);
                                setPicker(null);
                                triggerRef.current?.focus();
                                trigger();
                            },
                            () => setPicker(null),
                        ]}
                    />
                )}
                <div className={styles.axis}>
                    {hasSunTimes && (
                        <div className={styles.suns}>
                            {[day.rise, day.set].map((t, i) => (
                                <span key={i} className={styles.sun}>
                                    <span aria-hidden="true">
                                        {i ? "↓" : "↑"}
                                    </span>
                                    <span className={styles.sr}>
                                        {i
                                            ? tr
                                                ? "Gün batımı"
                                                : "Sunset"
                                            : tr
                                              ? "Gün doğumu"
                                              : "Sunrise"}
                                    </span>{" "}
                                    {clock(t)}
                                </span>
                            ))}
                        </div>
                    )}
                    {marks.length > 0 && (
                        <div className={styles.mks}>
                            {marks.map(([t, text], idx) => (
                                <span
                                    className={styles.mk}
                                    data-first={idx === 0 ? "" : undefined}
                                    key={t}
                                    style={{ left: percent(t) }}
                                >
                                    {text}
                                </span>
                            ))}
                        </div>
                    )}
                    <div className={styles.plot}>
                        <svg
                            aria-hidden="true"
                            viewBox="0 0 1440 100"
                            preserveAspectRatio="none"
                        >
                            <polyline
                                data-ghost-curve={altMode}
                                points={curves[altMode]}
                            />
                            <polyline
                                data-active-curve={mode}
                                points={"0,100 " + curves[mode] + " 1440,100"}
                            />
                        </svg>
                        {marks.map(([t]) => (
                            <i
                                key={t}
                                aria-hidden="true"
                                className={styles.stem}
                                style={{ left: percent(t) }}
                            />
                        ))}
                        <div
                            className={styles.cursor}
                            data-solar-cursor=""
                            style={{ left: percent(minute) }}
                        >
                            <i
                                style={{
                                    bottom:
                                        day.curve[Math.floor(minute / 5)]![
                                            mode
                                        ] *
                                            10 +
                                        "%",
                                }}
                            />
                        </div>
                    </div>
                    <DragRange
                        name="localTime"
                        label={
                            tr
                                ? "Örnek santralin yerel saati"
                                : "Local time at example plant"
                        }
                        min={0}
                        max={1439}
                        value={minute}
                        valueText={
                            (showPreviewTime
                                ? `${previewPrefix} ${time}`
                                : time) +
                            ", " +
                            reading
                        }
                        onChange={seek}
                        onStart={() => {
                            dragBaselineRef.current ??= reading;
                            cancel();
                        }}
                        onCancel={() => {
                            dragBaselineRef.current = null;
                        }}
                        onCommit={handleCommit}
                    />
                    <div aria-hidden="true" className={styles.hours}>
                        {[0, 3, 6, 9, 12, 15, 18, 21, 24].map((h) => (
                            <span key={h}>{String(h).padStart(2, "0")}</span>
                        ))}
                    </div>
                </div>
                <div className={styles.out}>
                    <small data-solar-summary="">
                        <span data-wide="">{wideSummary}</span>
                        <span data-narrow="">{narrowSummary}</span>
                    </small>
                    <strong className="solar-figure-wrap">
                        <SettleWash wash={wash} onClear={clear} />
                        <span className="figure">{reading}</span>
                    </strong>
                    {!dark && (
                        <span data-solar-preview={preview ? "" : undefined}>
                            {preview && (
                                <span data-wide="">{previewPrefix}, </span>
                            )}
                            {hourWindow}
                        </span>
                    )}
                </div>
                <div className={styles.mnt} data-solar-mount="">
                    {[true, false].map((value) => (
                        <button
                            type="button"
                            key={String(value)}
                            aria-pressed={value === tracker}
                            onClick={() => {
                                setTracker(value);
                                triggerWash(
                                    readingFor(
                                        minute,
                                        value ? "tracker" : "fixed",
                                        sun,
                                    ),
                                    reading,
                                );
                            }}
                        >
                            {value ? (
                                <>
                                    <span data-wide="">
                                        {tr
                                            ? "Yatay takipçi"
                                            : "Horizontal tracker"}
                                    </span>
                                    <span data-narrow="">
                                        {tr ? "Takipçi" : "Tracker"}
                                    </span>
                                </>
                            ) : (
                                <>
                                    <span>{tr ? "Sabit" : "Fixed"}</span>
                                    <span data-wide="">
                                        {`, 30° ${equatorWord}`}
                                    </span>
                                </>
                            )}
                        </button>
                    ))}
                </div>
                <p data-physics-readout="">{physicsLine}</p>
            </div>
        </div>
    );
}
