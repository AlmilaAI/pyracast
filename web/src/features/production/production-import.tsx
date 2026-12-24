"use client";
import { useLocale, useTranslations } from "next-intl";
import {
    type ReactNode,
    useEffect,
    useEffectEvent,
    useRef,
    useState,
} from "react";
import type { PlantScope } from "@/lib/api";
import { api, apiUrl } from "@/lib/api/client";
import { ApiError, displayMessage } from "@/lib/api/errors";
import { sendDownload } from "@/lib/api/lane";
import { useApiQuery } from "@/lib/api/query";
import { plantFilename, XLSX } from "@/lib/export-file";
import { useFormat } from "@/lib/format/use-format";
import { focusFragmentTarget, revealElement } from "@/lib/on-demand";
import type { components } from "@/lib/schema";
import { saveFile } from "@/lib/save-file";
import { useExportPlant } from "@/ui/export-plant";
import { useCodeLabel, useLabel } from "@/ui/vocabulary";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";

const importsPath =
    "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/production/imports/";
const jobPath = `${importsPath}{job_id}/` as const;
type Job = components["schemas"]["ProductionImportOutput"];
type Answers = components["schemas"]["ImportAnswersInput"];
type Unit = NonNullable<Answers["unit"]>;
type Column = {
    column: string;
    fits_capacity: boolean;
    refusal_code?: "no_unit_fits" | "formula_column";
    non_empty?: number;
    samples?: string[];
    inferred_unit?: Unit;
    unit_choices: Unit[];
    example_producing_row: Partial<{
        raw: string;
        start: string;
        end: string;
        value: string;
    }>;
};
const OPEN = new Set(["uploaded", "analysing", "review", "queued", "writing"]);
const BUSY = new Set(["uploading", "posting", "downloading"]);
const counts = [
    "writable",
    "unchanged",
    "displaced_typed",
    "displaced_saved",
    "standing_still",
    "refused",
    "gap_intervals",
] as const;
const findings = [
    "above_capacity",
    "spike",
    "frozen",
    "night_output",
    "no_production",
] as const;
type Finding = { count: number; days: number; first_days: string[] };
type Refusals = Record<string, number>;
type Progress = {
    days_done: number;
    days_total: number;
    written: number;
    unchanged: number;
    refused: number;
    gap_intervals: number;
    refused_by_reason?: Refusals;
    sensor_readings?: number;
};
type Sensor = {
    quantity: "light" | "panel_temperature";
    first_day: string;
    last_day: string;
    coverage_percent: number;
};
type Review = {
    writable?: number;
    unchanged?: number;
    displaced_typed?: number;
    displaced_imported?: number;
    displaced_earlier_entered?: number;
    displaced_meter?: number;
    standing_still?: number;
    findings?: Partial<Record<(typeof findings)[number], Finding>>;
    refused?: number;
    gap_intervals?: number;
    column_options: Column[];
    period?: { first_day: string; last_day: string; days: number };
    questions: string[];
    light_options?: string[];
    sensors?: Sensor[];
    column?: string;
    samples?: { raw: string; start: string; end: string; energy_mwh: number }[];
    refused_by_reason?: Refusals;
    warnings: (
        | "sun_offset_warning"
        | "timestamp_edge_sun_mismatch"
        | "plateau"
        | "sun_check_skipped"
    )[];
    offset_minutes?: number;
    offset_periods?: { first_day: string; last_day: string }[];
    file_basis?: Job["measurement_basis"];
    refusal_code?: string;
    interval_lengths?: number[];
    mixed_days?: Finding;
};
type Action =
    | { kind: "idle" | "uploading" | "posting" | "downloading" }
    | { kind: "error"; text: string }
    | { kind: "stale" };

function useReasons() {
    const locale = useLocale();
    const reason = useCodeLabel("ProductionImport.reasons");
    return (totals: Refusals = {}) =>
        Object.entries(totals)
            .map(([key, count]) => {
                const label = reason(key, "");
                return (
                    count > 0 &&
                    label &&
                    `${label} (${count.toLocaleString(locale)})`
                );
            })
            .filter(Boolean)
            .join(", ");
}

function namedDays(
    { first_days, days }: Finding,
    t: ReturnType<typeof useTranslations<"ProductionImport">>,
    format: ReturnType<typeof useFormat>,
) {
    return t("findings.days", {
        days: first_days.map((day) => format.longDay(day)).join(", "),
        more: days - first_days.length,
    });
}

/** How far the file's times are from daylight, and in which months if not in all. */
function timeShift(
    { offset_minutes, offset_periods }: Review,
    format: ReturnType<typeof useFormat>,
) {
    return {
        minutes: Math.abs(offset_minutes ?? 0),
        periods:
            offset_periods
                ?.map(
                    ({ first_day, last_day }) =>
                        `${format.longDay(first_day)} – ${format.longDay(last_day)}`,
                )
                .join(", ") ?? "none",
    };
}

function ImportStatus({
    job,
    status,
}: {
    job: Job;
    status: Exclude<Job["status"], "review">;
}) {
    const t = useTranslations("ProductionImport");
    const format = useFormat();
    const label = useLabel();
    const describe = useReasons();
    const progress = job.progress as Progress;
    const review = job.review as Review;
    const { written, unchanged, refused, gap_intervals: gaps } = progress;
    switch (status) {
        case "uploaded":
        case "analysing":
            return job.review_version > 1 ? t("updating") : t("reading");
        case "queued":
        case "writing":
            if (
                !progress.days_total ||
                (status === "queued" && !progress.days_done)
            )
                return t("queued");
            return t("writing", {
                done: progress.days_done,
                total: progress.days_total,
            });
        case "succeeded":
            if (!written && !refused && !progress.sensor_readings)
                return t("duplicate");
            return [
                written && t("success.written", { written }),
                unchanged && t("success.unchanged", { unchanged }),
                refused &&
                    t("success.refused", {
                        refused,
                        reasons: describe(progress.refused_by_reason),
                    }),
                gaps && t("success.gaps", { gaps }),
                progress.sensor_readings &&
                    t("success.sensors", {
                        readings: progress.sensor_readings,
                    }),
            ]
                .filter(Boolean)
                .join(" · ");
        case "refused": {
            const code = review.refusal_code;
            switch (code) {
                case "no_times":
                case "formula_column":
                case "no_valid_rows":
                case "no_unit_fits":
                case "zero_power_ceiling":
                case "file_limits":
                    return t(code);
                case "unsupported_interval":
                    return review.mixed_days
                        ? t("mixed_days", {
                              days: namedDays(review.mixed_days, t, format),
                          })
                        : t(code);
                case "sun_offset_exceeded":
                    return t(code, timeShift(review, format));
                case "wrong_meter_basis":
                    return review.file_basis
                        ? t(code, {
                              fileBasis: label(
                                  "MeasurementBasis",
                                  review.file_basis,
                              ),
                              plantBasis: label(
                                  "MeasurementBasis",
                                  job.measurement_basis,
                              ),
                          })
                        : t("refused");
                default:
                    return t("read_error");
            }
        }
        case "stopped": {
            const key =
                job.stop_reason === "attempts_exhausted"
                    ? "failed"
                    : job.stop_reason === "revisions_changed" && !written
                      ? "entries_changed"
                      : "stopped";
            return written && key !== "entries_changed"
                ? t(`${key}_partial`, { written })
                : t(key);
        }
        case "expired":
        case "cancelled":
            return written ? t(`${status}_partial`, { written }) : t(status);
    }
}

function FoundSensors({ sensors }: { sensors: Sensor[] }) {
    const t = useTranslations("ProductionImport.sensors");
    const format = useFormat();
    const [shown, other] = sensors;
    if (!shown) return null;
    return (
        <div>
            {t(other ? "both" : shown.quantity, {
                first: format.longDay(shown.first_day),
                last: format.longDay(shown.last_day),
                percent: shown.coverage_percent,
            })}
        </div>
    );
}

function ReviewImport({
    job,
    disabled,
    write,
    submit,
    addSensorsOnly,
    children,
}: {
    children: ReactNode;
    job: Job;
    disabled: boolean;
    write: boolean;
    submit: (answers?: Answers) => void;
    addSensorsOnly: () => void;
}) {
    const t = useTranslations("ProductionImport");
    const format = useFormat();
    const label = useLabel();
    const describe = useReasons();
    const review = job.review as Review;
    const locale = useLocale();
    const { questions, column_options: columns, period } = review;
    const displacedSaved =
        (review.displaced_imported || 0) +
        (review.displaced_earlier_entered || 0) +
        (review.displaced_meter || 0);
    const pick = questions.includes("column");
    const [answers, setAnswers] = useState<Answers>(() => {
        const initial: Answers = { review_version: job.review_version };
        if (pick) {
            const fits = columns.filter((option) => option.fits_capacity);
            if (fits.length === 1) initial.column = fits[0]?.column;
        }
        return initial;
    });
    const column = pick
        ? columns.find((c) => c.column === answers.column)
        : (columns.find((c) => c.column === review.column) ?? columns[0]);
    const edge = questions.includes("timestamp_edge");
    const pickLight = questions.includes("light_column");
    const sensors = review.sensors ?? [];
    const changesSaved = Boolean(
        review.writable &&
        (review.unchanged || review.displaced_typed || displacedSaved),
    );
    const example = column?.example_producing_row;
    const units = job.display_units;
    const minutes =
        review.interval_lengths?.join(" / ") ?? job.interval_minutes;
    const unit = job.file_unit || column?.inferred_unit;
    const locked = disabled || !write;
    const asking = questions.length > 0;
    const impossible =
        column && !column.inferred_unit && !column.unit_choices.length && !unit;
    const local = (value: string) =>
        value.includes("T") ? format.clock(value, job.timezone) : value;
    const set = (patch: Partial<Answers>) =>
        setAnswers((current) => ({ ...current, ...patch }));
    return (
        <section aria-label={t("heading")} className="import-review">
            <h3 tabIndex={-1}>{t("heading")}</h3>
            <div className="fine">{job.file_name}</div>
            {period && !edge && (
                <div>
                    {t("period", {
                        first: format.longDay(period.first_day),
                        last: format.longDay(period.last_day),
                        days: period.days,
                    })}
                </div>
            )}
            <dl className="import-facts">
                {[
                    minutes && [t("facts.interval"), t("minutes", { minutes })],
                    [
                        t("facts.basis"),
                        label("MeasurementBasis", job.measurement_basis),
                    ],
                    unit && [t("facts.file_unit"), unit],
                ].map(
                    (row) =>
                        row && (
                            <div key={row[0]}>
                                <dt>{row[0]}</dt>
                                <dd>{row[1]}</dd>
                            </div>
                        ),
                )}
            </dl>
            <FoundSensors sensors={sensors} />
            {!!review.samples?.length && <h4>{t("samples")}</h4>}
            {review.samples?.map((sample) => (
                <div key={sample.start} className="import-sample">
                    <span>
                        {sample.start.includes("T") &&
                            format.date(sample.start, job.timezone)}{" "}
                        {local(sample.start)}–{local(sample.end)}
                    </span>
                    <strong>
                        {sample.raw} {unit ?? answers.unit} →{" "}
                        {format.hourly(sample.energy_mwh, units)} {units.energy}
                    </strong>
                </div>
            ))}
            {review.warnings.map((key) =>
                key === "sun_offset_warning" ||
                key === "timestamp_edge_sun_mismatch" ? (
                    <p className="notice" key={key}>
                        {t(key, timeShift(review, format))}
                    </p>
                ) : null,
            )}
            <dl className="import-counts">
                {counts.map((key) => {
                    const value =
                        key === "displaced_saved"
                            ? displacedSaved
                            : review[key];
                    return value ? (
                        <div key={key}>
                            <dt>{t(`counts.${key}`)}</dt>
                            <dd>{value.toLocaleString(locale)}</dd>
                        </div>
                    ) : null;
                })}
                {findings.map((kind) => {
                    const finding = review.findings?.[kind];
                    return finding ? (
                        <div key={kind}>
                            <dt>
                                {t(`findings.${kind}`)}
                                <div className="fine">
                                    {namedDays(finding, t, format)}
                                </div>
                            </dt>
                            <dd>{finding.count.toLocaleString(locale)}</dd>
                        </div>
                    ) : null;
                })}
            </dl>
            {review.refused_by_reason && (
                <div className="fine">{describe(review.refused_by_reason)}</div>
            )}
            <form
                onSubmit={(event) => {
                    event.preventDefault();
                    submit(asking ? answers : undefined);
                }}
            >
                {pick && (
                    <label className="field">
                        {t("column")}
                        <select
                            required
                            disabled={locked}
                            value={answers.column ?? ""}
                            onChange={(event) =>
                                setAnswers({
                                    review_version: job.review_version,
                                    column: event.target.value,
                                    light_column: answers.light_column,
                                })
                            }
                        >
                            <option value="">—</option>
                            {columns.map((c) => (
                                <option key={c.column} value={c.column}>
                                    {c.column}
                                </option>
                            ))}
                        </select>
                    </label>
                )}
                {pickLight && (
                    <label className="field">
                        {t("light_column")}
                        <select
                            required
                            disabled={locked}
                            value={answers.light_column ?? ""}
                            onChange={(event) =>
                                set({ light_column: event.target.value })
                            }
                        >
                            <option value="">—</option>
                            {review.light_options?.map((option) => (
                                <option key={option} value={option}>
                                    {option}
                                </option>
                            ))}
                        </select>
                    </label>
                )}
                {asking && !!column?.non_empty && (
                    <p className="fine">
                        {t("rows", { count: column.non_empty })} ·{" "}
                        {column.samples?.join(" · ")}
                    </p>
                )}
                {impossible && (
                    <p role="alert">
                        {t(column.refusal_code ?? "no_unit_fits")}
                    </p>
                )}
                {edge && column && !impossible && (
                    <fieldset disabled={locked}>
                        <legend>{t("edge")}</legend>
                        {(["start", "end"] as const).map((key) => (
                            <label key={key} className="check-field">
                                <input
                                    type="radio"
                                    name="timestamp_edge"
                                    required
                                    checked={answers.timestamp_edge === key}
                                    onChange={() =>
                                        set({ timestamp_edge: key })
                                    }
                                />
                                <span>
                                    <span>{t(key)}</span>{" "}
                                    {example?.raw && (
                                        <span className="fine">
                                            {example.raw} → {example[key]}
                                        </span>
                                    )}
                                </span>
                            </label>
                        ))}
                    </fieldset>
                )}
                {asking &&
                    column &&
                    !unit &&
                    column.unit_choices.length > 0 && (
                        <fieldset disabled={locked}>
                            <legend>{t("unit")}</legend>
                            {column.unit_choices.map((choice) => (
                                <label key={choice} className="check-field">
                                    <input
                                        required
                                        name="unit"
                                        type="radio"
                                        checked={answers.unit === choice}
                                        onChange={() => set({ unit: choice })}
                                    />
                                    {choice}
                                </label>
                            ))}
                        </fieldset>
                    )}
                <div className="import-controls">
                    {write && !impossible && (
                        <button
                            type="submit"
                            className="button"
                            disabled={
                                disabled ||
                                !column ||
                                (edge && !answers.timestamp_edge) ||
                                (pickLight && !answers.light_column) ||
                                (!unit && !answers.unit)
                            }
                        >
                            {asking
                                ? t("actions.update")
                                : t("actions.confirm")}
                        </button>
                    )}
                    {write && !asking && sensors.length > 0 && changesSaved && (
                        <button
                            type="button"
                            className="button secondary"
                            disabled={disabled}
                            onClick={addSensorsOnly}
                        >
                            {t("actions.sensors_only")}
                        </button>
                    )}
                    {children}
                </div>
            </form>
        </section>
    );
}

function CancelImport({
    running,
    disabled,
    cancel,
}: {
    running: boolean;
    disabled: boolean;
    cancel: () => void;
}) {
    const t = useTranslations("ProductionImport");
    const dialog = useRef<HTMLDialogElement>(null);
    const close = () => dialog.current?.close();
    return (
        <>
            <button
                type="button"
                className="button secondary"
                disabled={disabled}
                onClick={() =>
                    running ? dialog.current?.showModal() : cancel()
                }
            >
                {t("actions.cancel")}
            </button>
            {running && (
                <dialog
                    ref={dialog}
                    aria-labelledby="stop-import-title"
                    aria-describedby="stop-import-effect"
                >
                    <h3 id="stop-import-title">{t("stopQuestion")}</h3>
                    <p id="stop-import-effect">{t("stopEffect")}</p>
                    <div className="import-controls">
                        <button
                            type="button"
                            className="button"
                            onClick={close}
                        >
                            {t("actions.keep")}
                        </button>
                        <button
                            type="button"
                            className="button danger"
                            disabled={disabled}
                            onClick={() => {
                                close();
                                cancel();
                            }}
                        >
                            {t("actions.stop")}
                        </button>
                    </div>
                </dialog>
            )}
        </>
    );
}

function stored(key: string, value?: string) {
    try {
        if (value === undefined) return localStorage.getItem(key);
        localStorage.setItem(key, value);
    } catch {
        return null;
    }
    return value;
}

export function ProductionImport({
    scope,
    current,
    onChanged,
    summary,
    children,
    footerAction,
    primaryUpload = false,
    historyLoading = false,
    awaitsApproval = false,
    editing,
}: {
    scope: PlantScope;
    current: boolean;
    onChanged: () => void;
    summary?: ReactNode;
    children?: ReactNode;
    footerAction?: ReactNode;
    primaryUpload?: boolean;
    historyLoading?: boolean;
    awaitsApproval?: boolean;
    editing: boolean;
}) {
    const plant = useExportPlant();
    const t = useTranslations("ProductionImport");
    const language = useLocale();
    const { write } = useWorkspaceCapabilities();
    const storageKey = `pyracast.dismissedImport.${scope.plant_id}`;
    const [hidden, setHidden] = useState(() => stored(storageKey));
    const picker = useRef<HTMLInputElement>(null);
    const reveal = useRef(0);
    const [action, setAction] = useState<Action>({ kind: "idle" });
    const reading = useApiQuery(importsPath, { path: scope });
    const { active, latest } = reading.data ?? {};
    const job = active ?? (String(latest?.id) === hidden ? null : latest);
    const reviewing = job?.status === "review";
    const held = awaitsApproval && job?.status === "queued";
    // A value being typed stays in view, and so does the day for a reader who cannot answer the review.
    const dayShown = !reviewing || editing || !write;
    const previous = useRef<number | null>(null);
    const changed = useEffectEvent(onChanged);
    const reload = useEffectEvent(() => reading.retry());
    const working = BUSY.has(action.kind);
    const polling = Boolean(active && !reviewing && !held && !working);
    useEffect(() => {
        if (!reading.loading && !historyLoading)
            focusFragmentTarget("production-import");
    }, [reading.loading, historyLoading]);
    useEffect(() => {
        if (!polling) return;
        const timer = setInterval(() => {
            if (!document.hidden) reload();
        }, 3000);
        return () => clearInterval(timer);
    }, [polling]);
    useEffect(() => {
        if (
            latest &&
            previous.current === latest.id &&
            Number(latest.progress.written) > 0
        )
            changed();
        previous.current = active?.id ?? null;
    }, [active, latest]);
    function report(error: unknown) {
        const code = error instanceof ApiError ? error.code : null;
        setAction(
            code === "production_import_stale_review"
                ? { kind: "stale" }
                : {
                      kind: "error",
                      text:
                          code === "production_import_in_progress"
                              ? t("busy")
                              : displayMessage(error, t("failed")),
                  },
        );
        reading.retry();
    }
    async function apply(request: Promise<Job>, uploading = false) {
        setAction({ kind: uploading ? "uploading" : "posting" });
        try {
            const result = await request;
            if (OPEN.has(result.status))
                reading.replace({ active: result, latest: latest ?? null });
            else {
                setHidden(null);
                reading.replace({ active: null, latest: result });
            }
            setAction({ kind: "idle" });
            if (awaitsApproval) onChanged();
        } catch (error) {
            report(error);
        }
    }
    function upload(file: File) {
        const problem = /\.xls$/i.test(file.name)
            ? "old"
            : !/\.(?:xlsx|csv)$/i.test(file.name)
              ? "unsupported"
              : file.size > 7 * 1024 * 1024
                ? "large"
                : null;
        if (problem) {
            setAction({ kind: "error", text: t(problem) });
            return;
        }
        const body = new FormData();
        body.append("file", file);
        reveal.current = 1;
        void apply(api.post(importsPath, { path: scope, body }), true);
    }
    async function download(job_id: number) {
        setAction({ kind: "downloading" });
        try {
            const url = apiUrl(`${jobPath}refused.xlsx`, {
                path: { ...scope, job_id },
            });
            const { blob } = await sendDownload(url, XLSX, language);
            saveFile(blob, plantFilename(plant.name, t("file")));
            setAction({ kind: "idle" });
        } catch (error) {
            report(error);
        }
    }
    const path = job?.id ? { ...scope, job_id: job.id } : null;
    const running =
        job?.status === "writing" || (job?.status === "queued" && !held);
    const progress = job?.progress as Progress | undefined;
    const controls = job && (
        <>
            {job.has_refused_rows && path && (
                <button
                    type="button"
                    className="button secondary"
                    disabled={working}
                    onClick={() => void download(path.job_id)}
                >
                    {t("actions.download")}
                </button>
            )}
            {active && write && path && (
                <CancelImport
                    key={active.id}
                    running={running}
                    disabled={working}
                    cancel={() =>
                        void apply(api.post(`${jobPath}cancel/`, { path }))
                    }
                />
            )}
            {!active && (
                <button
                    type="button"
                    className="button secondary"
                    onClick={() => {
                        const id = String(job.id);
                        setHidden(id);
                        stored(storageKey, id);
                    }}
                >
                    {t("actions.dismiss")}
                </button>
            )}
        </>
    );
    const topActive = action.kind === "uploading" || Boolean(active);
    useEffect(() => {
        if (!reveal.current) return;
        const el = document.getElementById("production-import");
        const target = reviewing
            ? (el?.querySelector<HTMLElement>("h3") ?? null)
            : reveal.current === 1 && topActive
              ? el
              : null;
        if (revealElement(target)) reveal.current = reviewing ? 0 : 2;
        else if (!topActive) reveal.current = 0;
    }, [topActive, reviewing]);
    const showUpload = Boolean(
        write &&
        current &&
        !active &&
        reading.data &&
        !working &&
        !historyLoading,
    );
    const hasBottomCard = Boolean(
        !topActive && (reading.error || action.kind === "error" || job),
    );
    const importBlock = (
        <div
            tabIndex={-1}
            className={`production-import${hasBottomCard ? " production-import-full" : ""}`}
            id="production-import"
        >
            {reading.error && (
                <div role="alert">
                    {reading.error}{" "}
                    <button
                        type="button"
                        className="button secondary"
                        onClick={reading.retry}
                    >
                        {t("retry")}
                    </button>
                </div>
            )}
            {(action.kind === "error" ||
                (action.kind === "stale" && reviewing)) && (
                <p role="alert" className="notice error">
                    {action.kind === "stale" ? t("stale") : action.text}
                </p>
            )}
            {action.kind === "uploading" ? (
                <p role="status">{t("reading")}</p>
            ) : (
                job && (
                    <div className="import-panel">
                        {job.status !== "review" && (
                            <div role="status" id="import-status">
                                {held ? (
                                    t("held")
                                ) : (
                                    <ImportStatus
                                        job={job}
                                        status={job.status}
                                    />
                                )}
                            </div>
                        )}
                        {running && progress && (
                            <>
                                <progress
                                    aria-labelledby="import-status"
                                    value={progress.days_done}
                                    max={progress.days_total || 1}
                                />
                                <div>{t("continues")}</div>
                            </>
                        )}
                        {reviewing && path ? (
                            <ReviewImport
                                key={`${job.id}-${job.review_version}`}
                                job={job}
                                write={write}
                                disabled={working || Boolean(reading.error)}
                                submit={(answers) =>
                                    void apply(
                                        api.post(
                                            answers
                                                ? `${jobPath}answers/`
                                                : `${jobPath}confirm/`,
                                            {
                                                path,
                                                body: answers ?? {
                                                    review_version:
                                                        job.review_version,
                                                },
                                            },
                                        ),
                                    )
                                }
                                addSensorsOnly={() =>
                                    void apply(
                                        api.post(`${jobPath}confirm/`, {
                                            path,
                                            body: {
                                                review_version:
                                                    job.review_version,
                                                sensors_only: true,
                                            },
                                        }),
                                    )
                                }
                            >
                                {controls}
                            </ReviewImport>
                        ) : (
                            <div className="import-controls">{controls}</div>
                        )}
                    </div>
                )
            )}
            {running && <div className="notice">{t("editWarning")}</div>}
            {showUpload && (
                <>
                    <button
                        type="button"
                        className={`button${primaryUpload ? "" : " secondary"}`}
                        data-fragment-target=""
                        aria-describedby="import-hint"
                        onClick={() => picker.current?.click()}
                    >
                        {t("choose")}
                    </button>
                    <span id="import-hint" className="fine">
                        {t("hint")}
                    </span>
                    <input
                        ref={picker}
                        hidden
                        type="file"
                        accept=".csv,.xlsx"
                        onChange={(e) => {
                            const file = e.target.files?.[0];
                            if (file) upload(file);
                            e.target.value = "";
                        }}
                    />
                </>
            )}
        </div>
    );
    const inFooter = !topActive && !primaryUpload;
    return (
        <>
            {topActive && importBlock}
            {dayShown && summary}
            {!topActive && primaryUpload && importBlock}
            {dayShown && children}
            {(footerAction || inFooter) && (
                <div className="production-footer">
                    {footerAction}
                    {inFooter && importBlock}
                </div>
            )}
        </>
    );
}
