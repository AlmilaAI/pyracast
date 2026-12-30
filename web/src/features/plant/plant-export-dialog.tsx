"use client";
import { useLocale, useTranslations } from "next-intl";
import {
    useId,
    useLayoutEffect,
    useRef,
    useState,
    type FormEvent,
} from "react";
import type { PlantScope } from "@/lib/api";
import { apiUrl } from "@/lib/api/client";
import { displayMessage } from "@/lib/api/errors";
import { plantDay, shiftDay } from "@/lib/format/time";
import { exportStem } from "@/lib/identity";
import { downloadServerWorkbook } from "@/lib/server-export";
import { useDateEcho } from "@/ui/date-echo";
import { useExportPlant } from "@/ui/export-plant";
import { RadioGroup } from "@/ui/radio-group";
import {
    EARLIEST_EXPORT_DATE,
    MAX_EXPORT_AHEAD_DAYS,
    presetRange,
    validateCustomRange,
    type ExportDateRange,
    type ExportPreset,
    type ExportRangeProblem,
} from "./plant-export-range";
import styles from "./plant-export-dialog.module.css";

const exportPath =
    "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/export/";

type DownloadState =
    | { status: "idle" | "preparing" | "started" }
    | { status: "failed"; message: string };

export function PlantExportDialog({
    scope,
    timezone,
    forecastInterval,
    onClose,
}: {
    scope: PlantScope;
    timezone: string;
    forecastInterval: number;
    onClose: () => void;
}) {
    const t = useTranslations("PlantExport");
    const locale = useLocale();
    const plant = useExportPlant();
    const id = useId();
    const dialog = useRef<HTMLDialogElement>(null);
    const startInput = useRef<HTMLInputElement>(null);
    const endInput = useRef<HTMLInputElement>(null);
    const running = useRef(false);

    const today = plantDay(timezone);
    const defaultCustom = presetRange("last_month", today)!;
    const [preset, setPreset] = useState<ExportPreset>("last_month");
    const [custom, setCustom] = useState<ExportDateRange>(defaultCustom);
    const [problem, setProblem] = useState<ExportRangeProblem | undefined>();
    const [state, setState] = useState<DownloadState>({ status: "idle" });

    const preparing = state.status === "preparing";

    useLayoutEffect(() => {
        if (dialog.current && !dialog.current.open) dialog.current.showModal();
    }, []);

    function closeWhenIdle() {
        if (!preparing && !running.current) onClose();
    }

    async function handleSubmit(event: FormEvent<HTMLFormElement>) {
        event.preventDefault();
        if (running.current || preparing) return;
        let range: ExportDateRange | undefined;
        if (preset === "custom") {
            const found = validateCustomRange(custom, today);
            if (found) {
                setProblem(found);
                (found.field === "start"
                    ? startInput
                    : endInput
                ).current?.focus();
                return;
            }
            range = custom;
        } else {
            range = presetRange(preset, today);
        }
        setProblem(undefined);
        running.current = true;
        setState({ status: "preparing" });
        try {
            const url = apiUrl(exportPath, {
                path: scope,
                query: range
                    ? { start_date: range.start, end_date: range.end }
                    : undefined,
            });
            const fallback = range
                ? `${exportStem(plant)}-${range.start}-${range.end}-${t("file")}.xlsx`
                : `${exportStem(plant)}-${t("file")}.xlsx`;
            await downloadServerWorkbook(url, locale, fallback);
            setState({ status: "started" });
        } catch (error) {
            setState({
                status: "failed",
                message: displayMessage(error, t("failed")),
            });
        } finally {
            running.current = false;
        }
    }

    const maxDate = shiftDay(today, MAX_EXPORT_AHEAD_DAYS);
    const options: readonly (readonly [ExportPreset, string])[] = [
        ["this_month", t("thisMonth")],
        ["last_month", t("lastMonth")],
        ["this_year", t("thisYear")],
        ["everything", t("everything")],
        ["custom", t("custom")],
    ];

    const startEcho = useDateEcho(custom.start);
    const endEcho = useDateEcho(custom.end);
    const startDescribedBy =
        [
            problem?.field === "start" ? `${id}-error` : "",
            startEcho ? `${id}-start-date` : "",
        ]
            .filter(Boolean)
            .join(" ") || undefined;
    const endDescribedBy =
        [
            problem?.field === "end" ? `${id}-error` : "",
            endEcho ? `${id}-end-date` : "",
        ]
            .filter(Boolean)
            .join(" ") || undefined;

    return (
        <dialog
            ref={dialog}
            className={styles.dialog}
            aria-labelledby={`${id}-title`}
            aria-describedby={`${id}-intro`}
            onCancel={(event) => {
                event.preventDefault();
                closeWhenIdle();
            }}
            onClose={closeWhenIdle}
        >
            <h2 id={`${id}-title`}>{t("title")}</h2>
            <p id={`${id}-intro`} className={styles.intro}>
                {forecastInterval === 15 ? t("introQuarter") : t("introHourly")}
            </p>
            <form onSubmit={(event) => void handleSubmit(event)} noValidate>
                <RadioGroup
                    name="export_range"
                    legend={t("range")}
                    value={preset}
                    options={options}
                    onChange={(next) => {
                        setPreset(next);
                        setProblem(undefined);
                        if (state.status === "failed")
                            setState({ status: "idle" });
                    }}
                />
                {preset === "custom" && (
                    <div className={styles.dates}>
                        <div className="field">
                            <label htmlFor={`${id}-start`}>
                                {t("startDate")}
                            </label>
                            <input
                                id={`${id}-start`}
                                type="date"
                                ref={startInput}
                                required
                                min={EARLIEST_EXPORT_DATE}
                                max={maxDate}
                                value={custom.start}
                                aria-invalid={
                                    problem?.field === "start" || undefined
                                }
                                aria-describedby={startDescribedBy}
                                onChange={(event) => {
                                    setCustom({
                                        ...custom,
                                        start: event.target.value,
                                    });
                                    setProblem(undefined);
                                }}
                            />
                            {startEcho && (
                                <span
                                    className="field-hint field-date-echo"
                                    id={`${id}-start-date`}
                                >
                                    {startEcho}
                                </span>
                            )}
                        </div>
                        <div className="field">
                            <label htmlFor={`${id}-end`}>{t("endDate")}</label>
                            <input
                                id={`${id}-end`}
                                type="date"
                                ref={endInput}
                                required
                                min={EARLIEST_EXPORT_DATE}
                                max={maxDate}
                                value={custom.end}
                                aria-invalid={
                                    problem?.field === "end" || undefined
                                }
                                aria-describedby={endDescribedBy}
                                onChange={(event) => {
                                    setCustom({
                                        ...custom,
                                        end: event.target.value,
                                    });
                                    setProblem(undefined);
                                }}
                            />
                            {endEcho && (
                                <span
                                    className="field-hint field-date-echo"
                                    id={`${id}-end-date`}
                                >
                                    {endEcho}
                                </span>
                            )}
                        </div>
                    </div>
                )}
                {problem && (
                    <p className={styles.error} id={`${id}-error`} role="alert">
                        {t(problem.message)}
                    </p>
                )}
                {state.status === "failed" && (
                    <p className={styles.error} role="alert">
                        {state.message}
                    </p>
                )}
                <p className="sr-only" role="status">
                    {preparing && t("preparing")}
                    {state.status === "started" && t("started")}
                </p>
                <div className={styles.actions}>
                    <button
                        type="submit"
                        className="button"
                        aria-busy={preparing}
                        disabled={preparing}
                    >
                        {preparing ? t("preparing") : t("download")}
                    </button>
                    <button
                        type="button"
                        className="button secondary"
                        disabled={preparing}
                        onClick={closeWhenIdle}
                    >
                        {t("close")}
                    </button>
                </div>
            </form>
        </dialog>
    );
}
