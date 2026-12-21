import { useTranslations } from "next-intl";
import {
    useId,
    useLayoutEffect,
    useRef,
    useState,
    useSyncExternalStore,
} from "react";
import { MISSING } from "@/lib/format/number";
import { useFormat } from "@/lib/format/use-format";
import { usePlantUnits } from "@/ui/plant-units";
import { ScrollRegion } from "@/ui/scroll-region";
import { ComparisonDate } from "./comparison-date";
import { ComparisonDay, useComparisonReason } from "./comparison-day";
import type { ComparisonDayData, Performance } from "./comparison-figures";

const PAGE_SIZE = 30;
const SPLIT_VIEW_QUERY = "(min-width: 1200px)";
const WIDE_COLUMNS_QUERY = "(min-width: 600px)";
const SERVER_FALSE = () => false;

function subscribeQuery(query: string, listener: () => void) {
    const media = window.matchMedia(query);
    media.addEventListener("change", listener);
    return () => media.removeEventListener("change", listener);
}

const subscribeSplit = (listener: () => void) =>
    subscribeQuery(SPLIT_VIEW_QUERY, listener);
const isSplit = () => window.matchMedia(SPLIT_VIEW_QUERY).matches;
const subscribeWide = (listener: () => void) =>
    subscribeQuery(WIDE_COLUMNS_QUERY, listener);
const isWide = () => window.matchMedia(WIDE_COLUMNS_QUERY).matches;

function revealHeading(heading: HTMLHeadingElement | null, focus: boolean) {
    if (focus) heading?.focus({ preventScroll: true });
    heading?.parentElement?.scrollIntoView({
        behavior: "instant",
        block: "start",
    });
}

export function DailyComparison({
    data,
    caption,
    selectedDay,
    onChooseDay,
    onCloseDay,
}: {
    data: Performance;
    caption: string;
    selectedDay?: string;
    onChooseDay: (day: string) => void;
    onCloseDay: () => void;
}) {
    const t = useTranslations("ForecastPerformance");
    const interval = useTranslations("ForecastIntervals");
    const format = useFormat();
    const units = usePlantUnits();
    const reason = useComparisonReason();
    const tableId = useId();
    const heading = useRef<HTMLHeadingElement>(null);
    const reveal = useRef<{ day: string; focus: boolean } | null>(null);
    const lastClosed = useRef<string | null>(null);
    const rowButtons = useRef<Map<string, HTMLButtonElement>>(new Map());
    const [pageOverride, setPageOverride] = useState<{
        selected: string | undefined;
        page: number;
    }>();

    const splitView = useSyncExternalStore(
        subscribeSplit,
        isSplit,
        SERVER_FALSE,
    );
    const wideColumns = useSyncExternalStore(
        subscribeWide,
        isWide,
        SERVER_FALSE,
    );
    const days = data.days.toReversed();
    const openableDays = days.filter((day) => day.hours.length > 0);
    const explicitSelected = selectedDay
        ? openableDays.find((day) => day.date === selectedDay)
        : undefined;
    const selected =
        explicitSelected ??
        openableDays.find((day) => day.compared_intervals > 0) ??
        openableDays[0];
    const detailPresented = splitView || explicitSelected != null;
    const openableIndex = selected ? openableDays.indexOf(selected) : -1;
    const selectedListIndex = selected ? days.indexOf(selected) : 0;
    const selectedPage = Math.floor(selectedListIndex / PAGE_SIZE);
    const pageCount = Math.ceil(days.length / PAGE_SIZE);
    const page =
        pageOverride && pageOverride.selected === selectedDay
            ? Math.min(pageOverride.page, Math.max(0, pageCount - 1))
            : selectedPage;
    const offset = page * PAGE_SIZE;
    const end = Math.min(offset + PAGE_SIZE, days.length);
    const activeDate = detailPresented ? selected?.date : undefined;

    useLayoutEffect(() => {
        const request = reveal.current;
        if (request && request.day === selectedDay) {
            reveal.current = null;
            revealHeading(heading.current, request.focus);
        }
    }, [selectedDay, activeDate]);

    useLayoutEffect(() => {
        if (selectedDay === undefined && lastClosed.current) {
            const target = rowButtons.current.get(lastClosed.current);
            if (target) {
                lastClosed.current = null;
                target.focus();
            }
        }
    }, [selectedDay, page]);

    const showPlanColumns =
        data.plan_state === "paired" || data.plan_state === "missing";
    const firstDay = days[0];
    const includeYear =
        firstDay != null &&
        days.length > 1 &&
        days.some(({ date }) => date.slice(0, 4) !== firstDay.date.slice(0, 4));
    const label = t("days_heading", { unit: units.energy });
    const countHeader = t(
        data.comparison_interval_minutes === 15
            ? "quarters_column"
            : wideColumns
              ? "hours_compared_column"
              : "hours_column",
    );

    function choose(day: string, focusHeading = true) {
        lastClosed.current = null;
        setPageOverride(undefined);
        if (day === selectedDay) {
            revealHeading(heading.current, focusHeading);
        } else {
            reveal.current = { day, focus: focusHeading };
        }
        onChooseDay(day);
    }

    function showPage(nextPage: number) {
        if (nextPage < 0 || nextPage >= pageCount) return;
        setPageOverride({ selected: selectedDay, page: nextPage });
    }

    function step(direction: -1 | 1) {
        const nextIndex = openableIndex + direction;
        const nextDay = openableDays[nextIndex];
        if (nextDay) {
            choose(
                nextDay.date,
                nextIndex + direction < 0 ||
                    nextIndex + direction >= openableDays.length,
            );
        }
    }

    function backToDays() {
        if (!selected) {
            onCloseDay();
            return;
        }
        lastClosed.current = selected.date;
        const closedPage = Math.floor(days.indexOf(selected) / PAGE_SIZE);
        setPageOverride({ selected: undefined, page: closedPage });
        onCloseDay();
    }

    function errorValue(value: number | null, marked: boolean) {
        if (value == null) {
            return (
                <>
                    <span aria-hidden="true">{MISSING}</span>
                    <span className="sr-only">
                        {interval("data_unavailable")}
                    </span>
                </>
            );
        }
        const formatted = format.summary(value, units);
        return marked ? (
            <strong>
                {formatted}
                <span className="sr-only"> {t("lower_error")}</span>
            </strong>
        ) : (
            formatted
        );
    }

    function rowCells(day: ComparisonDayData) {
        if (day.compared_intervals === 0) {
            return (
                <td colSpan={showPlanColumns ? 3 : 2} className="fine">
                    {reason(day.reason)}
                </td>
            );
        }
        return (
            <>
                <td>{format.recorded(day.compared_intervals)}</td>
                <td>
                    {errorValue(
                        day.forecast_error_total_mwh,
                        day.lower_error === "forecast",
                    )}
                </td>
                {showPlanColumns && (
                    <td>
                        {errorValue(
                            day.plan_error_total_mwh,
                            day.lower_error === "plan",
                        )}
                    </td>
                )}
            </>
        );
    }

    return (
        <div className="comparison-daily-layout">
            <section className="comparison-list">
                <h3>{label}</h3>
                {pageCount > 1 && (
                    <div className="comparison-pages">
                        <p className="fine" role="status">
                            {t("daily_page", {
                                first: offset + 1,
                                last: end,
                                total: days.length,
                            })}
                        </p>
                        <div
                            className="button-group"
                            role="group"
                            aria-label={label}
                        >
                            <button
                                type="button"
                                className="button secondary"
                                aria-controls={tableId}
                                aria-disabled={page === 0}
                                onClick={() => showPage(page - 1)}
                            >
                                {t("previous_page")}
                            </button>
                            <button
                                type="button"
                                className="button secondary"
                                aria-controls={tableId}
                                aria-disabled={page === pageCount - 1}
                                onClick={() => showPage(page + 1)}
                            >
                                {t("next_page")}
                            </button>
                        </div>
                    </div>
                )}
                <ScrollRegion label={label}>
                    <table
                        className="comparison-values comparison-list-table"
                        id={tableId}
                    >
                        <caption className="sr-only">{caption}</caption>
                        <thead>
                            <tr>
                                <th scope="col">{t("date")}</th>
                                <th scope="col">{countHeader}</th>
                                <th scope="col">{t("pyracast")}</th>
                                {showPlanColumns && (
                                    <th scope="col">{t("kgup")}</th>
                                )}
                            </tr>
                        </thead>
                        <tbody>
                            {days.slice(offset, end).map((day) => {
                                const openable = day.hours.length > 0;
                                const active =
                                    openable && day.date === activeDate;
                                const provisional =
                                    !data.all_provisional &&
                                    day.provisional_production !== "none";
                                return (
                                    <tr key={day.date}>
                                        <th scope="row">
                                            {openable ? (
                                                <button
                                                    type="button"
                                                    className="comparison-date-button"
                                                    ref={(el) => {
                                                        if (el) {
                                                            rowButtons.current.set(
                                                                day.date,
                                                                el,
                                                            );
                                                        } else {
                                                            rowButtons.current.delete(
                                                                day.date,
                                                            );
                                                        }
                                                    }}
                                                    aria-current={
                                                        active
                                                            ? "true"
                                                            : undefined
                                                    }
                                                    onClick={() =>
                                                        choose(day.date)
                                                    }
                                                >
                                                    <ComparisonDate
                                                        date={day.date}
                                                        includeYear={
                                                            includeYear
                                                        }
                                                        provisional={
                                                            provisional
                                                        }
                                                    />
                                                </button>
                                            ) : (
                                                <span className="comparison-date-plain">
                                                    <ComparisonDate
                                                        date={day.date}
                                                        includeYear={
                                                            includeYear
                                                        }
                                                        provisional={
                                                            provisional
                                                        }
                                                    />
                                                </span>
                                            )}
                                        </th>
                                        {rowCells(day)}
                                    </tr>
                                );
                            })}
                        </tbody>
                    </table>
                </ScrollRegion>
            </section>
            {detailPresented && selected && (
                <ComparisonDay
                    day={selected}
                    intervalMinutes={data.comparison_interval_minutes}
                    timezone={data.timezone}
                    heading={heading}
                    inRange
                    navigation={
                        splitView
                            ? undefined
                            : {
                                  previous:
                                      openableIndex >= 0 &&
                                      openableIndex < openableDays.length - 1,
                                  next: openableIndex > 0,
                                  step,
                                  back: backToDays,
                              }
                    }
                />
            )}
        </div>
    );
}
