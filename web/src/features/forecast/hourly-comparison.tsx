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
    saysOutage,
    type ComparisonDayData,
    type ComparisonInterval,
    type Performance,
} from "./comparison-figures";
import { useComparisonNames } from "./comparison-names";
import { MissingCell } from "./comparison-scores";
import { HourToggle } from "./hour-toggle";
import { ZeroPrice } from "./zero-price";
import "./comparison.css";

type Clock = (value: Instant) => string;
type FlashState = { key: string; phase: "peak" | "fade" } | null;
type JumpRequest = { key: string; trigger: HTMLButtonElement } | null;

const rowKey = (row: Pick<ComparisonInterval, "start" | "end">) =>
    `${row.start}/${row.end}`;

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
            {saysOutage(row) && (
                <span className="comparison-hour-difference">
                    {" "}
                    {t("outage")}
                </span>
            )}
            {row.curtailed && <span className="fine"> {t("curtailed")}</span>}
            {(row.zero_price || row.rejected_price != null) && (
                <span className="comparison-hour-difference">
                    {" "}
                    <ZeroPrice price={row.rejected_price} />
                </span>
            )}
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

type Target = {
    name: string;
    row: ComparisonInterval;
    side: "forecast" | "plan";
    difference: number;
    ties: number;
};

function jumpTarget(
    day: ComparisonDayData,
    side: Target["side"],
    name: string,
): Target | null {
    const worst = side === "forecast" ? day.worst_forecast : day.worst_plan;
    if (!worst) return null;
    const row = day.hours.find((hour) => hour.start === worst.start);
    if (!row) return null;
    const difference =
        side === "forecast" ? row.forecast_error_mwh : row.plan_error_mwh;
    return difference
        ? { name, row, side, difference, ties: worst.ties }
        : null;
}

function WorstJumpBanner({
    target,
    clock,
    onJump,
}: {
    target: Target;
    clock: Clock;
    onJump: (key: string, trigger: HTMLButtonElement) => void;
}) {
    const t = useTranslations("ForecastPerformance");
    const format = useFormat();
    const units = usePlantUnits();
    const { name, row, difference, ties } = target;
    const interval = `${clock(row.start)}–${clock(row.end)}`;
    const value = `${format.signedHourly(difference, units)}\u00A0${units.energy}`;
    return (
        <button
            type="button"
            className="button secondary comparison-jump"
            onClick={(event) => onJump(rowKey(row), event.currentTarget)}
        >
            <span>
                <span className="sr-only">
                    {t("largest_diff")} · {t("actual")} −{" "}
                </span>
                {name} · {interval}
                {ties > 0 && ` (${t("largest_diff_tied", { count: ties })})`}
            </span>
            <strong>
                {value} <span aria-hidden="true">→</span>
                <span className="sr-only"> {t("largest_diff_jump")}</span>
            </strong>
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
    const showPlanColumns =
        day.plan_state === "paired" || day.plan_state === "missing";
    const jumps = [
        jumpTarget(day, "forecast", names.forecast(day.forecast_name)),
        showPlanColumns ? jumpTarget(day, "plan", names.beside(beside)) : null,
    ].filter((target) => target !== null);

    const [openHours, setOpenHours] = useState<Record<string, boolean>>({});
    const [jumpRequest, setJumpRequest] = useState<JumpRequest>(null);
    const [focusedKey, setFocusedKey] = useState<string | null>(null);
    const [staticHighlightKey, setStaticHighlightKey] = useState<string | null>(
        null,
    );
    const [flash, setFlash] = useState<FlashState>(null);
    const targetRowRef = useRef<HTMLTableRowElement | null>(null);
    const worstKey = jumps.find(
        (target) => rowKey(target.row) === jumpRequest?.key,
    )
        ? (jumpRequest?.key ?? null)
        : null;

    const handleJump = (key: string, trigger: HTMLButtonElement) => {
        const hourStart = groups?.find((group) =>
            group.quarters.some((row) => rowKey(row) === key),
        )?.hour.start;
        if (hourStart != null) {
            setOpenHours((prev) =>
                prev[hourStart] ? prev : { ...prev, [hourStart]: true },
            );
        }
        setFlash(null);
        setJumpRequest({ key, trigger });
    };

    useEffect(() => {
        if (!jumpRequest || !worstKey) return;
        const row = targetRowRef.current;
        if (!row || row.dataset.rowKey !== jumpRequest.key) return;
        let cancelled = false;
        let frame1 = 0;
        let frame2 = 0;
        const { trigger } = jumpRequest;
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
    }, [jumpRequest, worstKey]);
    const planMatch = day.plan_matches_forecast;
    const planMatchText =
        planMatch?.kind === "compared"
            ? t("plan_same_as_pyracast", { count: day.compared_intervals })
            : planMatch?.forecast_time &&
              t("plan_same_as_other_forecast", {
                  time: planMatch.forecast_time,
                  count: day.compared_intervals,
              });
    const hasDifferences = rows.some(
        (row) => row.forecast_error_mwh != null || row.plan_error_mwh != null,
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
            <Heading>
                {jumps.length > 0 && (
                    <span className="fine" aria-hidden="true">
                        {t("largest_diff")}
                    </span>
                )}{" "}
                {label}
            </Heading>
            {planMatchText && (
                <p className="comparison-plan-match">{planMatchText}</p>
            )}
            {hasDifferences && (
                <p className="fine">
                    {showPlanColumns
                        ? t("small_numbers_note", {
                              beside: beside ?? "plan",
                          })
                        : t("difference_note")}
                </p>
            )}
            {jumps.length > 0 && (
                <div className="button-group comparison-jumps">
                    {jumps.map((jump) => (
                        <WorstJumpBanner
                            key={jump.side}
                            target={jump}
                            clock={clock}
                            onJump={handleJump}
                        />
                    ))}
                </div>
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
                            </th>
                            <th scope="col">
                                {showPlanColumns
                                    ? names.beside(beside)
                                    : t("difference")}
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
