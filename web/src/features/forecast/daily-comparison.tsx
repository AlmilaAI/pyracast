import { useTranslations } from "next-intl";
import { useId, useLayoutEffect, useRef, useState } from "react";
import { MISSING } from "@/lib/format/number";
import { useFormat } from "@/lib/format/use-format";
import { usePlantUnits } from "@/ui/plant-units";
import { ScrollRegion } from "@/ui/scroll-region";
import { ComparisonDate } from "./comparison-date";
import { ComparisonDay, useComparisonReason } from "./comparison-day";
import {
    hasComparisonValues,
    headToHead,
    hourlyScores,
    type ComparisonDayData,
    type ComparisonVerdict,
    type Performance,
} from "./comparison-figures";

const PAGE_SIZE = 30;

function revealHeading(heading: HTMLHeadingElement | null, focus: boolean) {
    if (focus) heading?.focus({ preventScroll: true });
    heading?.parentElement?.scrollIntoView({
        behavior: "instant",
        block: "start",
    });
}

export function DailyComparison({
    data,
    hasPlan,
    caption,
    mixedProvisional,
    showDayReason,
    selectedDay,
    onChooseDay,
}: {
    data: Performance;
    hasPlan: boolean;
    caption: string;
    mixedProvisional: boolean;
    showDayReason: boolean;
    selectedDay?: string;
    onChooseDay: (day: string) => void;
}) {
    const t = useTranslations("ForecastPerformance");
    const format = useFormat();
    const units = usePlantUnits();
    const reason = useComparisonReason();
    const tableId = useId();
    const heading = useRef<HTMLHeadingElement>(null);
    const reveal = useRef<{ day: string; focus: boolean }>(null);
    const rowButton = useRef<HTMLButtonElement>(null);
    const [override, setOverride] = useState<{ day: string; page: number }>();
    const [rowFocus, setRowFocus] = useState(false);
    const days = data.days.filter(hasComparisonValues).toReversed();
    const selected =
        days.find((day) => day.date === selectedDay) ??
        days.find((day) => day.status === "matched") ??
        days.find((day) => day.matched_intervals > 0) ??
        days[0];
    const selectedIndex = selected ? days.indexOf(selected) : 0;
    const selectedPage = Math.floor(selectedIndex / PAGE_SIZE);
    const pageCount = Math.ceil(days.length / PAGE_SIZE);
    const page =
        override && selected?.date === override.day
            ? Math.min(override.page, pageCount - 1)
            : selectedPage;
    const offset = page * PAGE_SIZE;
    const end = Math.min(offset + PAGE_SIZE, days.length);
    const date = selected?.date;
    useLayoutEffect(() => {
        const request = reveal.current;
        if (request && request.day === date) {
            reveal.current = null;
            revealHeading(heading.current, request.focus);
        }
    }, [date]);
    useLayoutEffect(() => {
        if (rowFocus && rowButton.current) {
            rowButton.current.focus();
        }
    }, [rowFocus, page]);
    if (!selected) return null;

    const includeYear = days.some(
        ({ date }) => date.slice(0, 4) !== selected.date.slice(0, 4),
    );
    const label = t("daily_values");
    const result = (outcome: ComparisonVerdict | null) =>
        outcome
            ? t("closer_value", {
                  closer: outcome.closer,
                  margin:
                      outcome.closer === "equal"
                          ? ""
                          : format.summary(outcome.margin_mwh, units),
              })
            : MISSING;
    function choose(day: string, focusHeading = true) {
        setOverride(undefined);
        setRowFocus(false);
        if (day === date) revealHeading(heading.current, focusHeading);
        else reveal.current = { day, focus: focusHeading };
        onChooseDay(day);
    }
    function showPage(page: number) {
        if (!selected || page < 0 || page >= pageCount) return;
        setRowFocus(false);
        setOverride({ day: selected.date, page });
    }
    function step(direction: -1 | 1) {
        const index = selectedIndex + direction;
        const day = days[index];
        if (day)
            choose(
                day.date,
                index + direction < 0 || index + direction >= days.length,
            );
    }
    function backToDays() {
        if (page === selectedPage) rowButton.current?.focus();
        else {
            setOverride(undefined);
            setRowFocus(true);
        }
    }
    function values(day: ComparisonDayData) {
        const score = hourlyScores(day);
        const hourly = hasPlan
            ? result(score.verdict)
            : format.summary(score.forecast, units);
        const daily = hasPlan
            ? result(
                  headToHead(day)
                      ? (day.plan_comparison?.daily_verdict ?? null)
                      : null,
              )
            : format.signedSummary(day.error_mwh, units);
        const waiting =
            day.reason === "production_not_in_yet" ? reason(day.reason) : null;
        if (day.reason && hourly === MISSING && daily === MISSING)
            return <td colSpan={2}>{reason(day.reason)}</td>;
        return (
            <>
                <td>{hourly === MISSING && waiting ? waiting : hourly}</td>
                <td>{daily === MISSING && waiting ? waiting : daily}</td>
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
                                <th scope="col">
                                    {t(
                                        hasPlan
                                            ? "closer_hour_column"
                                            : data.comparison_interval_minutes ===
                                                15
                                              ? "quarter_error_mw"
                                              : "hourly_error_mw",
                                        { unit: units.power },
                                    )}
                                </th>
                                <th scope="col">
                                    {t(
                                        hasPlan
                                            ? "closer_day_column"
                                            : "forecast_difference_mwh",
                                        { unit: units.energy },
                                    )}
                                </th>
                            </tr>
                        </thead>
                        <tbody>
                            {days.slice(offset, end).map((day) => {
                                const active = day.date === selected.date;
                                return (
                                    <tr key={day.date}>
                                        <th scope="row">
                                            <button
                                                type="button"
                                                className="comparison-date-button"
                                                ref={
                                                    active
                                                        ? rowButton
                                                        : undefined
                                                }
                                                aria-current={
                                                    active ? "true" : undefined
                                                }
                                                onClick={() => choose(day.date)}
                                            >
                                                <ComparisonDate
                                                    date={day.date}
                                                    includeYear={includeYear}
                                                    provisional={
                                                        mixedProvisional &&
                                                        day.provisional_production !==
                                                            "none"
                                                    }
                                                />
                                            </button>
                                        </th>
                                        {values(day)}
                                    </tr>
                                );
                            })}
                        </tbody>
                    </table>
                </ScrollRegion>
            </section>
            <ComparisonDay
                day={selected}
                hasPlan={hasPlan}
                timezone={data.timezone}
                provisional={
                    mixedProvisional &&
                    selected.provisional_production !== "none"
                }
                heading={heading}
                navigation={{
                    previous: selectedIndex < days.length - 1,
                    next: selectedIndex > 0,
                    step,
                    back: backToDays,
                }}
                showReason={showDayReason}
            />
        </div>
    );
}
