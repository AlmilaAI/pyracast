import { useLocale, useTranslations } from "next-intl";
import {
    useEffect,
    useId,
    useRef,
    useState,
    type ReactNode,
    type RefObject,
    type SubmitEvent,
} from "react";
import { ControlField, Select } from "@/ui/form";
import { shiftDay, shiftYear } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";

type Period = { start: string; end: string };
function periodOptions(
    latest: string,
    firstForecast?: string | null,
    firstDailyForecast?: string | null,
) {
    const today = shiftDay(latest, 1);
    const yearAgo = shiftYear(today, -1);
    const lastMonthEnd = shiftDay(`${today.slice(0, 7)}-01`, -1);
    const recordStart =
        firstForecast && firstForecast <= latest
            ? firstForecast > yearAgo
                ? firstForecast
                : yearAgo
            : undefined;
    return [
        { label: "last_week", start: shiftDay(latest, -6), end: latest },
        { label: "last_month", start: shiftDay(latest, -29), end: latest },
        {
            label: "last_calendar_month",
            start: `${lastMonthEnd.slice(0, 7)}-01`,
            end: lastMonthEnd,
        },
        // Without earlier days calculated afterwards it is the whole record.
        ...(recordStart &&
        firstDailyForecast &&
        firstDailyForecast > recordStart &&
        firstDailyForecast <= latest
            ? [
                  {
                      label: "daily_record",
                      start: firstDailyForecast,
                      end: latest,
                  } as const,
              ]
            : []),
        ...(recordStart
            ? [
                  {
                      label: "whole_record",
                      // A longer record is cut to the year a range may span.
                      text:
                          recordStart === yearAgo
                              ? "last_12_months"
                              : "whole_record",
                      start: recordStart,
                      end: latest,
                  } as const,
              ]
            : []),
    ] as const;
}

type Problem = {
    field: keyof Period;
    message:
        | "enter_start"
        | "enter_end"
        | "past_date"
        | "end_before_start"
        | "over_one_year";
};

function rangeProblem(
    { start, end }: Period,
    latest: string,
): Problem | undefined {
    if (start.length !== 10) return { field: "start", message: "enter_start" };
    if (end.length !== 10) return { field: "end", message: "enter_end" };
    if (start > latest) return { field: "start", message: "past_date" };
    if (end > latest) return { field: "end", message: "past_date" };
    if (end < start) return { field: "end", message: "end_before_start" };
    if (end >= shiftYear(start, 1))
        return { field: "end", message: "over_one_year" };
}

export function ComparisonPeriod({
    period,
    defaultDay,
    latest,
    firstForecast,
    firstDailyForecast,
    whole,
    onChoose,
    time,
    timeControl,
    picker,
    children,
}: {
    period?: Period;
    defaultDay: string;
    latest: string;
    firstForecast?: string | null;
    firstDailyForecast?: string | null;
    whole?: boolean;
    onChoose: (period: Period | undefined, whole?: boolean) => void;
    time?: string;
    timeControl: ReactNode;
    picker: RefObject<HTMLSelectElement | null>;
    children: ReactNode;
}) {
    const t = useTranslations("ForecastPerformance");
    const locale = useLocale();
    const format = useFormat();
    const fieldsId = useId();
    const controls = useRef<HTMLDivElement>(null);
    const disclosure = useRef<HTMLButtonElement>(null);
    const [expanded, setExpanded] = useState(false);
    const source = useTranslations("DataSource");
    function collapse() {
        setExpanded(false);
        disclosure.current?.focus();
    }
    const startInput = useRef<HTMLInputElement>(null);
    const endInput = useRef<HTMLInputElement>(null);
    const presets = periodOptions(latest, firstForecast, firstDailyForecast);
    const [chosen, setChosen] = useState<string>();
    const preferred = whole ? "whole_record" : chosen;
    const matches = presets.filter(
        (preset) => preset.start === period?.start && preset.end === period.end,
    );
    const matchingPreset = (
        matches.find(({ label }) => label === preferred) ?? matches[0]
    )?.label;
    const active = period ? matchingPreset : "latest_compared_day";
    const customLabel =
        period && matchingPreset === undefined
            ? new Intl.DateTimeFormat(locale === "en" ? "en-GB" : locale, {
                  day: "numeric",
                  month: "short",
                  year: "numeric",
                  timeZone: "UTC",
              }).formatRange(new Date(period.start), new Date(period.end))
            : undefined;
    const key = period
        ? `${period.start}/${period.end}`
        : "latest_compared_day";
    const [draft, setDraft] = useState<{
        key: string;
        period: Period;
        problem?: Problem;
    }>();
    useEffect(() => {
        const group = controls.current;
        if (!expanded || !group) return;
        function escape(event: KeyboardEvent) {
            if (event.key === "Escape") {
                setDraft(undefined);
                collapse();
            }
        }
        group.addEventListener("keydown", escape);
        return () => group.removeEventListener("keydown", escape);
    }, [expanded]);
    const editing = draft?.key === key ? draft : undefined;
    const values = editing?.period ??
        period ?? { start: defaultDay, end: defaultDay };
    const problem = editing?.problem;

    function choose(next: Period | undefined, nextWhole?: boolean) {
        closeEditor();
        if (expanded) collapse();
        if (
            next?.start !== period?.start ||
            next?.end !== period?.end ||
            nextWhole !== whole
        )
            onChoose(next, nextWhole);
    }

    function choosePreset(value: string) {
        if (value === "custom_range") {
            setDraft({ key, period: values });
            return;
        }
        if (value === "applied_custom") {
            closeEditor();
            return;
        }
        if (value === "latest_compared_day") {
            choose(undefined);
            return;
        }
        const preset = presets.find(({ label }) => label === value);
        if (!preset) return;
        const nextWhole = value === "whole_record" || undefined;
        setChosen(nextWhole ? undefined : value);
        choose(preset, nextWhole);
    }

    function closeEditor() {
        setDraft(undefined);
        picker.current?.focus();
    }

    function apply(event: SubmitEvent) {
        event.preventDefault();
        const problem = rangeProblem(values, latest);
        if (problem) {
            setDraft({ key, period: values, problem });
            (problem.field === "start"
                ? startInput
                : endInput
            ).current?.focus();
            return;
        }
        choose(values);
    }

    return (
        <div
            className="comparison-period"
            role="group"
            aria-label={t("filters")}
            data-expanded={expanded}
            ref={controls}
            data-applied-custom={
                !editing && active === undefined ? "" : undefined
            }
        >
            <div className="comparison-filters">
                <button
                    type="button"
                    ref={disclosure}
                    className="button secondary comparison-disclosure"
                    aria-expanded={expanded}
                    aria-controls={fieldsId + "-selectors"}
                    onClick={() => setExpanded(!expanded)}
                >
                    <span>
                        <span className="sr-only">{t("filters")} · </span>
                        {period && period.start !== period.end
                            ? new Intl.DateTimeFormat(locale, {
                                  day: "numeric",
                                  month: "short",
                                  year: "numeric",
                                  timeZone: "UTC",
                              }).formatRange(
                                  new Date(period.start),
                                  new Date(period.end),
                              )
                            : format.day(period?.start ?? defaultDay)}{" "}
                        · {time ?? source("automatic")}
                    </span>
                    <span aria-hidden="true">{expanded ? "▴" : "▾"}</span>
                </button>
                <div
                    id={fieldsId + "-selectors"}
                    className="comparison-selectors"
                >
                    <div className="comparison-range">
                        <Select
                            ref={picker}
                            label={t("period")}
                            value={
                                editing
                                    ? "custom_range"
                                    : (active ?? "applied_custom")
                            }
                            onChange={(event) =>
                                choosePreset(event.target.value)
                            }
                        >
                            <option value="latest_compared_day">
                                {t("latest_compared_day")}
                            </option>
                            {presets.map((preset) => (
                                <option key={preset.label} value={preset.label}>
                                    {preset.label === "daily_record"
                                        ? t(preset.label, {
                                              // Within one year the day needs no year.
                                              date: format.shortDay(
                                                  preset.start,
                                                  preset.start,
                                                  "short",
                                              ),
                                          })
                                        : t(
                                              "text" in preset
                                                  ? preset.text
                                                  : preset.label,
                                          )}
                                </option>
                            ))}
                            {customLabel && (
                                <option value="applied_custom">
                                    {customLabel}
                                </option>
                            )}
                            <option value="custom_range">
                                {t("custom_range")}
                            </option>
                        </Select>
                    </div>
                    {timeControl}
                </div>
                {children}
            </div>
            <div className="comparison-editor" id={fieldsId} hidden={!editing}>
                {editing && (
                    <form
                        className="forecast-controls comparison-custom"
                        onSubmit={apply}
                        noValidate
                    >
                        {(["start", "end"] as const).map((field) => (
                            <ControlField
                                key={field}
                                label={t(
                                    field === "start"
                                        ? "start_date"
                                        : "end_date",
                                )}
                            >
                                <input
                                    type="date"
                                    ref={
                                        field === "start"
                                            ? startInput
                                            : endInput
                                    }
                                    required
                                    value={values[field]}
                                    max={latest}
                                    aria-invalid={
                                        problem?.field === field || undefined
                                    }
                                    aria-describedby={
                                        problem?.field === field
                                            ? `${fieldsId}-error`
                                            : `${fieldsId}-limit`
                                    }
                                    onChange={(event) =>
                                        setDraft({
                                            key,
                                            period: {
                                                ...values,
                                                [field]: event.target.value,
                                            },
                                        })
                                    }
                                />
                            </ControlField>
                        ))}
                        <div className="button-group">
                            <button className="button" type="submit">
                                {t("load_performance")}
                            </button>
                            <button
                                className="button secondary"
                                type="button"
                                onClick={closeEditor}
                            >
                                {t("cancel_range")}
                            </button>
                        </div>
                        <p className="fine" id={`${fieldsId}-limit`}>
                            {t("range_limit")}
                        </p>
                        {problem && (
                            <p
                                className="fine comparison-error"
                                id={`${fieldsId}-error`}
                                role="alert"
                            >
                                {t(problem.message)}
                            </p>
                        )}
                    </form>
                )}
            </div>
        </div>
    );
}
