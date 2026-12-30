import { useTranslations } from "next-intl";
import {
    useEffect,
    useId,
    useRef,
    useState,
    type CSSProperties,
    type RefObject,
    type TransitionEvent,
} from "react";
import type { Instant } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { usePlantUnits } from "@/ui/plant-units";
import { ScrollRegion } from "@/ui/scroll-region";
import {
    comparedQuarterHours,
    type ComparisonDayData,
    type ComparisonInterval,
    type Performance,
} from "./comparison-figures";
import { useComparisonNames } from "./comparison-names";
import { MissingCell } from "./comparison-scores";
import { HourToggle } from "./hour-toggle";
import { worstScoredInterval, type WorstInterval } from "./worst-interval";

type Clock = (value: Instant) => string;
type FlashState = { key: string; phase: "peak" | "fade" } | null;
type JumpRequest = { seq: number; key: string } | null;

const rowKey = (row: Pick<ComparisonInterval, "start" | "end">) =>
    `${row.start}/${row.end}`;

const JUMP_BANNER_STYLE: CSSProperties = {
    width: "100%",
    flexWrap: "wrap",
    justifyContent: "space-between",
    textAlign: "left",
    fontWeight: 400,
    fontVariantNumeric: "tabular-nums",
    borderLeft: "4px solid var(--amber-684)",
};

const JUMP_ACTION_STYLE: CSSProperties = {
    color: "var(--teal-753)",
    fontWeight: 600,
    whiteSpace: "nowrap",
};

function isInterruptedScroll(result: unknown): boolean {
    return (
        typeof result === "object" &&
        result !== null &&
        "interrupted" in result &&
        (result as { interrupted?: unknown }).interrupted === true
    );
}

function targetRowStyle(
    focused: boolean,
    staticHighlight: boolean,
    phase: "peak" | "fade" | undefined,
): CSSProperties | undefined {
    if (!focused && !phase) return undefined;
    const style: CSSProperties = {};
    if (focused) {
        style.outline = "2px solid var(--amber-684)";
        style.outlineOffset = "-2px";
        if (staticHighlight) {
            style.backgroundColor = "var(--amber-65)";
        }
    }
    if (phase === "peak") {
        style.backgroundColor = "var(--amber-65)";
    } else if (phase === "fade") {
        style.transition = "background-color 1.6s ease-out";
    }
    return style;
}

function Interval({ row, clock }: { row: ComparisonInterval; clock: Clock }) {
    const t = useTranslations("ForecastPerformance");
    return (
        <>
            <time dateTime={row.start}>{clock(row.start)}</time>–
            <time dateTime={row.end}>{clock(row.end)}</time>
            {row.outage && (
                <span className="comparison-hour-difference">
                    {" "}
                    {t("outage")}
                </span>
            )}
            {row.curtailed && <span className="fine"> {t("curtailed")}</span>}
        </>
    );
}

function Energy({ value }: { value: number | null }) {
    const format = useFormat();
    const units = usePlantUnits();
    return value == null ? <MissingCell /> : format.hourly(value, units);
}

function SmallDifference({
    value,
    marked,
}: {
    value: number | null;
    marked: boolean;
}) {
    const t = useTranslations("ForecastPerformance");
    const format = useFormat();
    const units = usePlantUnits();
    if (value == null) return null;
    const formatted = format.signedHourly(value, units);
    return (
        <span className="comparison-hour-difference">
            {marked ? (
                <strong>
                    {formatted}
                    <span className="sr-only"> {t("lower_error")}</span>
                </strong>
            ) : (
                formatted
            )}
        </span>
    );
}

function ComparedCells({
    row,
    withPlan,
}: {
    row: ComparisonInterval;
    withPlan?: boolean;
}) {
    const format = useFormat();
    const units = usePlantUnits();
    return (
        <>
            <td>
                <Energy value={row.actual_energy_mwh} />
            </td>
            <td>
                <Energy value={row.forecast_energy_mwh} />
                {withPlan && (
                    <SmallDifference
                        value={row.forecast_error_mwh}
                        marked={row.lower_error === "forecast"}
                    />
                )}
            </td>
            <td>
                {withPlan ? (
                    <>
                        <Energy value={row.planned_energy_mwh} />
                        <SmallDifference
                            value={row.plan_error_mwh}
                            marked={row.lower_error === "plan"}
                        />
                    </>
                ) : row.forecast_error_mwh == null ? (
                    <MissingCell />
                ) : (
                    format.signedHourly(row.forecast_error_mwh, units)
                )}
            </td>
        </>
    );
}

function WorstJumpBanner({
    worst,
    clock,
    buttonRef,
    onJump,
}: {
    worst: WorstInterval;
    clock: Clock;
    buttonRef: RefObject<HTMLButtonElement | null>;
    onJump: () => void;
}) {
    const t = useTranslations("ForecastPerformance");
    const format = useFormat();
    const units = usePlantUnits();
    const interval = `${clock(worst.row.start)}–${clock(worst.row.end)}`;
    const value = `${format.signedHourly(worst.row.forecast_error_mwh, units)}\u00A0${units.energy}`;
    return (
        <button
            ref={buttonRef}
            type="button"
            className="button secondary"
            style={JUMP_BANNER_STYLE}
            onClick={onJump}
        >
            <span>
                {t("largest_diff", { interval, value })}
                {worst.ties > 0 &&
                    ` (${t("largest_diff_tied", { count: worst.ties })})`}
            </span>
            <span style={JUMP_ACTION_STYLE}>
                {t("largest_diff_jump")}
                <span aria-hidden="true"> →</span>
            </span>
        </button>
    );
}

type TargetRowState = {
    worstKey: string | null;
    focusedKey: string | null;
    staticHighlightKey: string | null;
    flash: FlashState;
    onFocus: (key: string) => void;
    onBlur: () => void;
    onFlashEnd: (event: TransitionEvent<HTMLTableRowElement>) => void;
};

function QuarterHourRows({
    hour,
    quarters,
    clock,
    open,
    onToggle,
    target,
    targetRowRef,
}: {
    hour: ComparisonInterval;
    quarters: ComparisonInterval[];
    clock: Clock;
    open: boolean;
    onToggle: () => void;
    target: TargetRowState;
    targetRowRef: RefObject<HTMLTableRowElement | null>;
}) {
    const id = useId();
    const rowIds = quarters.map((_, index) => `${id}-q${index}`);
    return (
        <>
            <tr className="forecast-hour-row">
                <th scope="row" className="comparison-interval">
                    <HourToggle open={open} rowIds={rowIds} onToggle={onToggle}>
                        <Interval row={hour} clock={clock} />
                    </HourToggle>
                </th>
                <ComparedCells row={hour} />
            </tr>
            {open &&
                quarters.map((row, index) => {
                    const key = rowKey(row);
                    const isWorst = key === target.worstKey;
                    return (
                        <tr
                            key={key}
                            id={rowIds[index]}
                            ref={isWorst ? targetRowRef : undefined}
                            tabIndex={isWorst ? -1 : undefined}
                            data-row-key={isWorst ? key : undefined}
                            className="forecast-quarter-row"
                            style={
                                isWorst
                                    ? targetRowStyle(
                                          target.focusedKey === key,
                                          target.staticHighlightKey === key,
                                          target.flash?.key === key
                                              ? target.flash.phase
                                              : undefined,
                                      )
                                    : undefined
                            }
                            onFocus={
                                isWorst ? () => target.onFocus(key) : undefined
                            }
                            onBlur={isWorst ? target.onBlur : undefined}
                            onTransitionEnd={
                                isWorst ? target.onFlashEnd : undefined
                            }
                        >
                            <th scope="row" className="comparison-interval">
                                <Interval row={row} clock={clock} />
                            </th>
                            <ComparedCells row={row} />
                        </tr>
                    );
                })}
        </>
    );
}

type HourlyComparisonProps = {
    day: ComparisonDayData;
    beside: Performance["beside"];
    intervalMinutes: number;
    timezone: string;
    headingLevel: "h3" | "h4";
};

function HourlyComparisonBody({
    day,
    beside,
    intervalMinutes,
    timezone,
    headingLevel,
}: HourlyComparisonProps) {
    const t = useTranslations("ForecastPerformance");
    const format = useFormat();
    const units = usePlantUnits();
    const names = useComparisonNames();
    const Heading = headingLevel;
    const rows = day.hours;
    const groups =
        intervalMinutes === 15
            ? comparedQuarterHours(day, timezone)
            : undefined;
    const worst = worstScoredInterval(rows, groups);
    const worstKey = worst ? rowKey(worst.row) : null;

    const [openHours, setOpenHours] = useState<Record<string, boolean>>({});
    const [jumpRequest, setJumpRequest] = useState<JumpRequest>(null);
    const [focusedKey, setFocusedKey] = useState<string | null>(null);
    const [staticHighlightKey, setStaticHighlightKey] = useState<string | null>(
        null,
    );
    const [flash, setFlash] = useState<FlashState>(null);
    const targetRowRef = useRef<HTMLTableRowElement | null>(null);
    const jumpButtonRef = useRef<HTMLButtonElement | null>(null);

    const handleJump = () => {
        if (!worst) return;
        const { hourStart } = worst;
        if (hourStart != null) {
            setOpenHours((prev) =>
                prev[hourStart] ? prev : { ...prev, [hourStart]: true },
            );
        }
        setJumpRequest((prev) => ({
            seq: (prev?.seq ?? 0) + 1,
            key: rowKey(worst.row),
        }));
    };

    useEffect(() => {
        if (!jumpRequest) return;
        const row = targetRowRef.current;
        if (!row || row.dataset.rowKey !== jumpRequest.key) return;
        let cancelled = false;
        let frame1 = 0;
        let frame2 = 0;
        const trigger = jumpButtonRef.current;
        const reduced = window.matchMedia(
            "(prefers-reduced-motion: reduce)",
        ).matches;
        const pending: unknown = row.scrollIntoView({
            behavior: reduced ? "auto" : "smooth",
            block: "center",
            inline: "nearest",
        });
        void Promise.resolve(pending).then((result) => {
            if (cancelled || !row.isConnected || isInterruptedScroll(result)) {
                return;
            }
            const active = document.activeElement;
            if (
                active &&
                active !== document.body &&
                active !== trigger &&
                active !== row
            ) {
                return;
            }
            row.focus({ preventScroll: true });
            if (reduced) {
                setFlash(null);
                setStaticHighlightKey(jumpRequest.key);
            } else {
                setStaticHighlightKey(null);
                setFlash({ key: jumpRequest.key, phase: "peak" });
                frame1 = window.requestAnimationFrame(() => {
                    frame2 = window.requestAnimationFrame(() => {
                        if (!cancelled) {
                            setFlash({ key: jumpRequest.key, phase: "fade" });
                        }
                    });
                });
            }
        });
        return () => {
            cancelled = true;
            window.cancelAnimationFrame(frame1);
            window.cancelAnimationFrame(frame2);
        };
    }, [jumpRequest]);

    const showPlanColumns =
        day.plan_state === "paired" || day.plan_state === "missing";
    const planMatch = day.plan_matches_forecast;
    const planMatchText =
        planMatch?.kind === "compared"
            ? t("plan_same_as_pyracast", { count: day.compared_intervals })
            : planMatch?.forecast_time &&
              t("plan_same_as_other_forecast", {
                  time: planMatch.forecast_time,
                  count: day.compared_intervals,
              });
    const small = showPlanColumns && (
        <span className="comparison-hour-difference">
            {t("small_difference")}
        </span>
    );
    const label = t("hours_heading", { unit: units.energy });
    const clock = format.intervals(
        timezone,
        rows.map(({ start, end }) => [start, end]),
    );
    const target: TargetRowState = {
        worstKey,
        focusedKey,
        staticHighlightKey,
        flash,
        onFocus: (key) => setFocusedKey(key),
        onBlur: () => {
            setFocusedKey(null);
            setStaticHighlightKey(null);
        },
        onFlashEnd: (event) => {
            if (
                event.target !== event.currentTarget ||
                event.propertyName !== "background-color"
            ) {
                return;
            }
            setFlash((current) => (current?.phase === "fade" ? null : current));
        },
    };

    return (
        <section className="comparison-hours-section">
            <Heading>{label}</Heading>
            {planMatchText && (
                <p className="comparison-plan-match">{planMatchText}</p>
            )}
            {worst && (
                <WorstJumpBanner
                    worst={worst}
                    clock={clock}
                    buttonRef={jumpButtonRef}
                    onJump={handleJump}
                />
            )}
            <ScrollRegion label={label}>
                <table className="comparison-values comparison-hours">
                    <caption className="sr-only">
                        <time dateTime={day.date}>{format.day(day.date)}</time>
                    </caption>
                    <thead>
                        <tr>
                            <th scope="col">{t("hour")}</th>
                            <th scope="col">{t("actual")}</th>
                            <th scope="col">
                                {names.forecast(day.forecast_name)}
                                {small}
                            </th>
                            <th scope="col">
                                {showPlanColumns
                                    ? names.beside(beside)
                                    : t("difference")}
                                {small}
                            </th>
                        </tr>
                    </thead>
                    <tbody>
                        {groups
                            ? groups.map(({ hour, quarters }) => (
                                  <QuarterHourRows
                                      key={hour.start}
                                      hour={hour}
                                      quarters={quarters}
                                      clock={clock}
                                      open={Boolean(openHours[hour.start])}
                                      onToggle={() =>
                                          setOpenHours((prev) => ({
                                              ...prev,
                                              [hour.start]: !prev[hour.start],
                                          }))
                                      }
                                      target={target}
                                      targetRowRef={targetRowRef}
                                  />
                              ))
                            : rows.map((row) => {
                                  const key = rowKey(row);
                                  const isWorst = key === worstKey;
                                  return (
                                      <tr
                                          key={key}
                                          ref={
                                              isWorst ? targetRowRef : undefined
                                          }
                                          tabIndex={isWorst ? -1 : undefined}
                                          data-row-key={
                                              isWorst ? key : undefined
                                          }
                                          style={
                                              isWorst
                                                  ? targetRowStyle(
                                                        target.focusedKey ===
                                                            key,
                                                        target.staticHighlightKey ===
                                                            key,
                                                        target.flash?.key ===
                                                            key
                                                            ? target.flash.phase
                                                            : undefined,
                                                    )
                                                  : undefined
                                          }
                                          onFocus={
                                              isWorst
                                                  ? () => target.onFocus(key)
                                                  : undefined
                                          }
                                          onBlur={
                                              isWorst
                                                  ? target.onBlur
                                                  : undefined
                                          }
                                          onTransitionEnd={
                                              isWorst
                                                  ? target.onFlashEnd
                                                  : undefined
                                          }
                                      >
                                          <th
                                              scope="row"
                                              className="comparison-interval"
                                          >
                                              <Interval
                                                  row={row}
                                                  clock={clock}
                                              />
                                          </th>
                                          <ComparedCells
                                              row={row}
                                              withPlan={showPlanColumns}
                                          />
                                      </tr>
                                  );
                              })}
                    </tbody>
                </table>
            </ScrollRegion>
        </section>
    );
}

export function HourlyComparison(props: HourlyComparisonProps) {
    return (
        <HourlyComparisonBody
            key={`${props.day.date}:${props.intervalMinutes}`}
            {...props}
        />
    );
}
