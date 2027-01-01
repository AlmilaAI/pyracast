import { useTranslations } from "next-intl";
import {
    useId,
    useLayoutEffect,
    useRef,
    useState,
    useSyncExternalStore,
} from "react";
import type { PlantScope } from "@/lib/api";
import { ScrollRegion } from "@/ui/scroll-region";
import { ComparisonDate } from "./comparison-date";
import {
    ComparisonDay,
    ComparisonUpdate,
    useComparisonReason,
} from "./comparison-day";
import {
    dayProvisional,
    planIsComparedForecast,
    scoredIntervals,
    type ComparisonDayData,
    type Performance,
} from "./comparison-figures";
import { useComparisonNames } from "./comparison-names";
import { ShareCells } from "./comparison-scores";

const PAGE_SIZE = 30;
const SPLIT_VIEW_QUERY = "(min-width: 1200px)";
const SERVER_FALSE = () => false;

function subscribeSplit(listener: () => void) {
    const media = window.matchMedia(SPLIT_VIEW_QUERY);
    media.addEventListener("change", listener);
    return () => media.removeEventListener("change", listener);
}

const isSplit = () => window.matchMedia(SPLIT_VIEW_QUERY).matches;

function revealHeading(heading: HTMLHeadingElement | null, focus: boolean) {
    if (focus) heading?.focus({ preventScroll: true });
    heading
        ?.closest(".comparison-day-heading")
        ?.scrollIntoView({ behavior: "instant", block: "start" });
}

export function DailyComparison({
    scope,
    data,
    caption,
    selectedDay,
    onChooseDay,
    onCloseDay,
}: {
    scope: PlantScope;
    data: Performance;
    caption: string;
    selectedDay?: string;
    onChooseDay: (day: string) => void;
    onCloseDay: () => void;
}) {
    const t = useTranslations("ForecastPerformance");
    const reason = useComparisonReason();
    const names = useComparisonNames();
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
    const showPlan = data.plan_state !== "none";
    const days = data.days.toReversed();
    const openableDays = days.filter((day) => day.hours.length > 0);
    const explicitSelected = selectedDay
        ? openableDays.find((day) => day.date === selectedDay)
        : undefined;
    const selected =
        explicitSelected ??
        openableDays.find(
            (day) => day.compared_intervals > 0 || day.score_intervals > 0,
        ) ??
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

    const firstDay = days[0];
    const includeYear =
        firstDay != null &&
        days.length > 1 &&
        days.some(({ date }) => date.slice(0, 4) !== firstDay.date.slice(0, 4));
    const quarterly = data.comparison_interval_minutes === 15;
    const label = t("error_share");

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

    function stepTo(day: string) {
        const index = openableDays.findIndex(({ date }) => date === day);
        choose(day, index === 0 || index === openableDays.length - 1);
    }

    function backToDays(day: ComparisonDayData) {
        lastClosed.current = day.date;
        const closedPage = Math.floor(days.indexOf(day) / PAGE_SIZE);
        setPageOverride({ selected: undefined, page: closedPage });
        onCloseDay();
    }

    function inSummary(day: ComparisonDayData) {
        if (data.plan_state === "paired") return day.plan_state === "paired";
        return data.forecast_error_total_mwh == null
            ? scoredIntervals(day) > 0
            : day.compared_intervals > 0;
    }

    function forecastNote({ forecast_name: name }: ComparisonDayData) {
        const headed = data.forecast_name;
        return name !== headed && (name === "model" || headed === "model")
            ? names.forecast(name)
            : undefined;
    }

    function comparedPart(day: ComparisonDayData) {
        const compared = scoredIntervals(day);
        const total = day.hours.length;
        if (compared === 0 || compared >= total) return undefined;
        return t(quarterly ? "compared_quarters" : "compared_hours", {
            compared,
            total,
        });
    }

    function rowCells(day: ComparisonDayData) {
        if (!scoredIntervals(day)) {
            return (
                <td colSpan={showPlan ? 2 : 1} className="fine">
                    {reason(day.reason, day.forecast_name)}
                </td>
            );
        }
        return <ShareCells source={day} showPlan={showPlan} />;
    }

    return (
        <div className="comparison-daily-layout">
            <section className="comparison-list">
                <h3>{label}</h3>
                {pageCount > 1 && (
                    <div className="toolbar comparison-pages">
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
                                <th scope="col">
                                    {names.forecast(data.forecast_name)}
                                </th>
                                {showPlan && (
                                    <th scope="col">
                                        {names.beside(data.beside)}
                                    </th>
                                )}
                            </tr>
                        </thead>
                        <tbody>
                            {days.slice(offset, end).map((day) => {
                                const openable = day.hours.length > 0;
                                const active =
                                    openable && day.date === activeDate;
                                const summarized = inSummary(day);
                                const dateCell = (
                                    <>
                                        <ComparisonDate
                                            date={day.date}
                                            includeYear={includeYear}
                                            provisional={
                                                summarized &&
                                                data.evidence.provisional ===
                                                    "all"
                                                    ? "none"
                                                    : dayProvisional(day)
                                            }
                                            forecastName={forecastNote(day)}
                                            provisionalRecordDays={
                                                day.provisional_record_days ??
                                                null
                                            }
                                            sameAsForecast={planIsComparedForecast(
                                                day,
                                            )}
                                            comparedPart={comparedPart(day)}
                                        />
                                        <ComparisonUpdate day={day} />
                                        {day.hours.some(
                                            (hour) => hour.outage,
                                        ) && (
                                            <span className="fine">
                                                {" "}
                                                · {t("outage")}
                                            </span>
                                        )}
                                    </>
                                );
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
                                                    {dateCell}
                                                </button>
                                            ) : (
                                                <span className="comparison-date-plain">
                                                    {dateCell}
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
                    scope={scope}
                    day={selected}
                    beside={data.beside}
                    intervalMinutes={data.comparison_interval_minutes}
                    timezone={data.timezone}
                    heading={heading}
                    inRange
                    navigation={
                        splitView
                            ? undefined
                            : {
                                  previous:
                                      openableDays[openableIndex + 1]?.date,
                                  next: openableDays[openableIndex - 1]?.date,
                                  select: stepTo,
                                  back: () => backToDays(selected),
                              }
                    }
                />
            )}
        </div>
    );
}
