import {
    useEffect,
    useId,
    useLayoutEffect,
    useMemo,
    useRef,
    useState,
} from "react";
import { SettleWash, useSettleWash } from "./settle-wash";
import {
    clock,
    exampleMW,
    fixedIncidence,
    tilt,
    type Place,
    type SolarDay,
    type Sun,
} from "./solar";
import { enSolarHubs, loadProvinces, trQuickHubs } from "./places";
import { normalizeTurkishSearch } from "./turkish-search";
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

function readingFor(
    sourceDay: SolarDay,
    today: SolarDay,
    tomorrow: SolarDay,
    atMinute: number,
    forMode: "fixed" | "tracker",
    tr: boolean,
    lockedTomorrow = false,
    sun?: Sun,
): string {
    if (isDarkHourAt(sourceDay, atMinute, sun)) {
        const useTom = lockedTomorrow || atMinute >= 720;
        const total = (useTom ? tomorrow : today).hours.reduce(
            (s, v) => s + v[forMode],
            0,
        );
        return (
            (useTom
                ? tr
                    ? "Yarın "
                    : "Tomorrow "
                : tr
                  ? "Bugün "
                  : "Today ") +
            fmtNum(total, 1, tr) +
            " MWh"
        );
    }
    return (
        fmtNum(sourceDay.hours[Math.floor(atMinute / 60)]![forMode], 2, tr) +
        " MWh"
    );
}

function physicsReadout(
    tr: boolean,
    south: boolean,
    eq: string,
    day: SolarDay,
    today: SolarDay,
    tomorrow: SolarDay,
    sun: Sun,
    minute: number,
    dark: boolean,
    lockedTomorrow: boolean,
): string {
    const polarNight = tr
        ? "Güneş gün boyu ufkun altında; üretim olmaz."
        : "The sun stays below the horizon all day, so there is no output.";
    if (!day.samples.length) return polarNight;
    if (dark) {
        const ref = lockedTomorrow || minute >= 720 ? tomorrow : today;
        if (!ref.samples.length) return polarNight;
        const fTot = ref.hours.reduce((s, h) => s + h.fixed, 0);
        const tTot = ref.hours.reduce((s, h) => s + h.tracker, 0);
        if (fTot > tTot) {
            return tr
                ? `Takipçi gece yatay durur. Bu mevsimde 30° ${eq} sabit panel günlük toplamda daha çok üretir.`
                : `Trackers lie flat at night. At this time of year, 30° ${eq} fixed panels produce more over the day.`;
        }
        return tr
            ? "Takipçi gece yatay durur; gündüz güneşi izleyerek sabah ve akşam üretimini artırır."
            : "Trackers lie flat at night, then follow the sun, adding morning and evening output.";
    }
    if (sun.altitude <= 0) {
        return tr
            ? "Güneş ufkun altında; bu saatin üretimi gün ışığı olan bölümünden gelir."
            : "The sun is below the horizon; this hour’s output comes from its daylit part.";
    }
    const altDeg = Math.max(1, Math.round(sun.altitude));
    if (fixedIncidence(sun, south) <= 0) {
        return tr
            ? `Güneş ufkun ${altDeg}° üstünde ama 30° ${eq} sabit panelin arkasında.`
            : `The sun is ${altDeg}° up but behind the 30° ${eq} fixed panels.`;
    }
    const fNow = exampleMW(sun, false, south);
    const tNow = exampleMW(sun, true, south);
    if (fNow > tNow + 0.15) {
        return tr
            ? `Güneş ${altDeg}° yükseklikte: 30° ${eq} sabit panel ışığı yatay eksenli takipçiden daha dik alır.`
            : `With the sun at ${altDeg}°, panels fixed at 30° ${eq} face it more directly than a horizontal N–S tracker.`;
    }
    if (tNow > fNow + 0.15) {
        const tiltDeg = tilt(sun);
        const ang = Math.round(Math.abs(tiltDeg));
        const suffix = tr
            ? `bu saatte 30° ${eq} sabit panelden fazla üretir.`
            : `outproduces 30° ${eq} fixed panels this hour.`;
        if (ang < 5) {
            return tr
                ? `Yataya yakın duran takipçi ${suffix}`
                : `The near-flat tracker ${suffix}`;
        }
        const dir =
            tiltDeg >= 0 ? (tr ? "doğuya" : "east") : tr ? "batıya" : "west";
        return tr
            ? `K–G eksenli takipçi ${ang}° ${dir} dönük; ${suffix}`
            : `Tilted ${ang}° ${dir}, the N–S tracker ${suffix}`;
    }
    return tr
        ? "Bu saatte sabit panel ile takipçinin üretimi birbirine yakın."
        : "Fixed and tracking panels produce about the same this hour.";
}

const samePlace = (a: Place, b: Place) =>
    a.name === b.name && a.zone === b.zone;

function CityPicker({
    p: [id, tr, place, visitor, anchorRef, onSelect, onClose],
}: {
    p: readonly [
        string,
        boolean,
        Place,
        Place,
        React.RefObject<HTMLButtonElement | null>,
        (next: Place) => void,
        () => void,
    ];
}) {
    const panelRef = useRef<HTMLDivElement>(null);
    const inputRef = useRef<HTMLInputElement>(null);
    const [query, setQuery] = useState("");
    const [provinces, setProvinces] = useState<readonly Place[]>(trQuickHubs);
    const [loadErr, setLoadErr] = useState(false);
    const [retry, setRetry] = useState(0);
    const [box, setBox] = useState<
        readonly [left: number, y: number, up: boolean, maxH: number]
    >([16, 160, true, 360]);

    useEffect(() => {
        let active = true;
        void loadProvinces()
            .then((all) => {
                if (active) {
                    setProvinces(all);
                    setLoadErr(false);
                }
            })
            .catch(() => {
                if (active) setLoadErr(true);
            });
        return () => {
            active = false;
        };
    }, [retry]);

    useLayoutEffect(() => {
        const panel = panelRef.current;
        if (panel && typeof panel.showPopover === "function") {
            try {
                panel.showPopover();
            } catch {
                // Already open.
            }
        }
        inputRef.current?.focus({ preventScroll: true });
        const placePanel = () => {
            const btn = anchorRef.current;
            if (!btn) return;
            const r = btn.getBoundingClientRect();
            const above = r.top - 16;
            const below = innerHeight - r.bottom - 16;
            const up = above >= 220 || above >= below;
            setBox([
                Math.max(12, Math.min(r.left, Math.max(12, innerWidth - 352))),
                Math.max(
                    8,
                    Math.round(up ? innerHeight - r.top + 8 : r.bottom + 8),
                ),
                up,
                Math.max(120, Math.min(396, Math.floor(up ? above : below))),
            ]);
        };
        placePanel();
        addEventListener("resize", placePanel);
        addEventListener("scroll", placePanel, { passive: true });
        return () => {
            removeEventListener("resize", placePanel);
            removeEventListener("scroll", placePanel);
        };
    }, [anchorRef]);

    useEffect(() => {
        const onKey = (e: KeyboardEvent) => {
            if (e.key === "Escape") {
                e.preventDefault();
                onClose();
                anchorRef.current?.focus();
            }
        };
        const onDown = (e: PointerEvent) => {
            const t = e.target as Node | null;
            if (
                t &&
                !panelRef.current?.contains(t) &&
                !anchorRef.current?.contains(t)
            ) {
                onClose();
            }
        };
        document.addEventListener("keydown", onKey);
        document.addEventListener("pointerdown", onDown);
        return () => {
            document.removeEventListener("keydown", onKey);
            document.removeEventListener("pointerdown", onDown);
        };
    }, [anchorRef, onClose]);

    const q = normalizeTurkishSearch(query);
    const hubs = tr ? trQuickHubs : enSolarHubs;
    const showVisitor =
        !hubs.some((item) => samePlace(item, visitor)) ||
        !samePlace(place, visitor);

    const catalog = useMemo(() => {
        if (tr) return provinces;
        const seen = new Set<string>();
        return [visitor, ...enSolarHubs, ...provinces].filter((item) => {
            const k = `${item.name}|${item.zone}`;
            if (seen.has(k)) return false;
            seen.add(k);
            return true;
        });
    }, [tr, visitor, provinces]);

    const list = useMemo(
        () =>
            q
                ? catalog.filter((i) =>
                      normalizeTurkishSearch(i.name).includes(q),
                  )
                : catalog,
        [catalog, q],
    );

    const title = tr ? "Örnek santralin ili" : "Example plant location";
    const searchLabel = tr ? "İl ara" : "Search cities";

    return (
        <div
            ref={panelRef}
            id={id}
            popover="manual"
            role="dialog"
            aria-label={title}
            className={styles.pop}
            style={{
                left: box[0] + "px",
                top: box[2] ? "auto" : box[1] + "px",
                bottom: box[2] ? box[1] + "px" : "auto",
                maxHeight: box[3] + "px",
            }}
        >
            <div data-head="">
                <strong>{title}</strong>
                <button
                    type="button"
                    onClick={() => {
                        onClose();
                        anchorRef.current?.focus();
                    }}
                >
                    {tr ? "Kapat" : "Close"}
                </button>
            </div>
            <input
                ref={inputRef}
                type="search"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                placeholder={searchLabel}
                aria-label={searchLabel}
            />
            {loadErr && (
                <div data-err="">
                    <span>
                        {tr
                            ? "İl listesi yüklenemedi."
                            : "Could not load city list."}
                    </span>
                    <button
                        type="button"
                        onClick={() => {
                            setLoadErr(false);
                            setRetry((n) => n + 1);
                        }}
                    >
                        {tr ? "Tekrar dene" : "Retry"}
                    </button>
                </div>
            )}
            {!q && (
                <div data-hubs="">
                    {showVisitor && (
                        <button
                            type="button"
                            aria-pressed={samePlace(place, visitor)}
                            onClick={() => onSelect(visitor)}
                        >
                            {visitor.name}
                        </button>
                    )}
                    {hubs
                        .filter((h) => !samePlace(h, visitor))
                        .slice(0, 6)
                        .map((h) => (
                            <button
                                key={h.name}
                                type="button"
                                aria-pressed={samePlace(place, h)}
                                onClick={() => onSelect(h)}
                            >
                                {h.name}
                            </button>
                        ))}
                </div>
            )}
            <div data-list="">
                {list.length === 0 ? (
                    <p data-empty="">
                        {tr ? "Eşleşen il yok." : "No matching city."}
                    </p>
                ) : (
                    list.map((item) => (
                        <button
                            key={`${item.name}-${item.zone}`}
                            type="button"
                            aria-pressed={samePlace(place, item)}
                            onClick={() => onSelect(item)}
                        >
                            {item.name}
                        </button>
                    ))
                )}
            </div>
        </div>
    );
}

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
    today: SolarDay,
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
        today,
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

    const [pickerOpen, setPickerOpen] = useState(false);
    const pickerId = useId();
    const triggerRef = useRef<HTMLButtonElement>(null);

    const mode = tracker ? "tracker" : "fixed";
    const altMode = tracker ? "fixed" : "tracker";
    const south = place.latitude < 0;
    const dark = isDarkHourAt(day, minute, sun);
    const lockedTomorrow = night && isTomorrow;
    const reading = readingFor(
        day,
        today,
        tomorrow,
        minute,
        mode,
        tr,
        lockedTomorrow,
        sun,
    );

    const dragBaselineRef = useRef<string | null>(null);
    const { wash, trigger, clear, cancel } = useSettleWash();
    function triggerWash(nextReading: string, previous: string) {
        dragBaselineRef.current = null;
        if (nextReading !== previous) trigger();
    }

    const percent = (value: number) => timelineScale(value) + "%";
    const points = useMemo(
        () =>
            svgPoints(
                day.curve.map((v, i) => [
                    i * 5,
                    Number(outputScale(v[mode]).toFixed(1)),
                ]),
            ),
        [day, mode],
    );
    const ghostPoints = useMemo(
        () =>
            svgPoints(
                day.curve.map((v, i) => [
                    i * 5,
                    Number(outputScale(v[altMode]).toFixed(1)),
                ]),
            ),
        [day, altMode],
    );

    const [
        time,
        hourWindow,
        previewPrefix,
        wideSummary,
        narrowSummary,
        equatorWord,
        marks,
    ] = useMemo(() => {
        const h = Math.floor(minute / 60);
        const ex = tr ? "örnek 10 MW" : "10 MW example";
        const prefix = isTomorrow
            ? tr
                ? "Yarın"
                : "Tomorrow"
            : tr
              ? "Bugün"
              : "Today";
        const dateLabel = fmtDayMonth(dayDate, tr);
        const total = fmtNum(
            day.hours.reduce((s, v) => s + v[mode], 0),
            1,
            tr,
        );
        const wide =
            night && !dark
                ? `${dateLabel} · ${ex}, ` +
                  (tr
                      ? `açık havada ${total} MWh`
                      : `${total} MWh in clear sky`)
                : `${dateLabel} · ${ex}, ` + (tr ? "açık hava" : "clear sky");
        return [
            clock(minute),
            `${clock(h * 60)}–${clock((h + 1) * 60)}`,
            prefix,
            wide,
            night ? `${prefix} · ${ex}` : wide,
            south ? (tr ? "kuzey" : "north") : tr ? "güney" : "south",
            turkey
                ? ([
                      [750, "12:30 " + (tr ? "teklif" : "bid")],
                      [930, "15:30 " + (tr ? "KGÜP" : "schedule")],
                  ] as const)
                : [],
        ] as const;
    }, [
        tr,
        south,
        day,
        dayDate,
        mode,
        minute,
        night,
        dark,
        isTomorrow,
        turkey,
    ]);

    const physicsLine = useMemo(
        () =>
            physicsReadout(
                tr,
                south,
                equatorWord,
                day,
                today,
                tomorrow,
                sun,
                minute,
                dark,
                lockedTomorrow,
            ),
        [
            tr,
            south,
            equatorWord,
            day,
            today,
            tomorrow,
            sun,
            minute,
            dark,
            lockedTomorrow,
        ],
    );

    const hasSunTimes = day.rise > 0 && day.set < 1439;

    function handleCommit(value: number, via: CommitSource) {
        const snapped = via === "pointer" ? softSnapGate(value, turkey) : value;
        if (snapped !== value) seek(snapped);
        triggerWash(
            readingFor(day, today, tomorrow, snapped, mode, tr, lockedTomorrow),
            dragBaselineRef.current ?? reading,
        );
    }

    return (
        <div className={styles.bar} data-solar-strip="" data-nosnippet="">
            <div className={styles.row}>
                <div className={styles.rd}>
                    <button
                        ref={triggerRef}
                        type="button"
                        data-place=""
                        aria-expanded={pickerOpen}
                        aria-controls={pickerOpen ? pickerId : undefined}
                        onClick={() => setPickerOpen((o) => !o)}
                    >
                        <span>{place.name}</span>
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
                    {preview ? (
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
                            const nextTarget =
                                night && live
                                    ? readingFor(
                                          isTomorrow ? tomorrow : today,
                                          today,
                                          tomorrow,
                                          720,
                                          mode,
                                          tr,
                                          lockedTomorrow,
                                      )
                                    : readingFor(
                                          day,
                                          today,
                                          tomorrow,
                                          nowMin,
                                          mode,
                                          tr,
                                          lockedTomorrow,
                                      );
                            seek(null);
                            triggerWash(nextTarget, reading);
                        }}
                    >
                        {tr ? "Şimdi" : "Now"}
                        {night &&
                            (live ? (
                                <span data-wide=""> {clock(nowMin)}</span>
                            ) : (
                                ` ${clock(nowMin)}`
                            ))}
                        {night && <span aria-hidden="true"> ☾</span>}
                    </button>
                </div>
                {pickerOpen && (
                    <CityPicker
                        p={[
                            pickerId,
                            tr,
                            place,
                            visitor,
                            triggerRef,
                            (next) => {
                                onPlace(next);
                                setPickerOpen(false);
                                triggerRef.current?.focus();
                                trigger();
                            },
                            () => setPickerOpen(false),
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
                                points={ghostPoints}
                            />
                            <polyline
                                data-active-curve={mode}
                                points={"0,100 " + points + " 1440,100"}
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
                            (preview ? `${previewPrefix} ${time}` : time) +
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
                        {wideSummary === narrowSummary ? (
                            wideSummary
                        ) : (
                            <>
                                <span data-wide="">{wideSummary}</span>
                                <span data-narrow="">{narrowSummary}</span>
                            </>
                        )}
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
                    {[false, true].map((value) => (
                        <button
                            type="button"
                            key={String(value)}
                            aria-pressed={value === tracker}
                            onClick={() => {
                                setTracker(value);
                                triggerWash(
                                    readingFor(
                                        day,
                                        today,
                                        tomorrow,
                                        minute,
                                        value ? "tracker" : "fixed",
                                        tr,
                                        lockedTomorrow,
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
