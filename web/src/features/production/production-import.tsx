"use client";
import { useLocale, useTranslations } from "next-intl";
import { useEffect, useEffectEvent, useRef, useState } from "react";
import type { PlantScope } from "@/lib/api";
import { api, apiUrl } from "@/lib/api/client";
import { ApiError, displayMessage } from "@/lib/api/errors";
import { sendDownload } from "@/lib/api/lane";
import { useApiQuery } from "@/lib/api/query";
import { useFormat } from "@/lib/format/use-format";
import type { components } from "@/lib/schema";
import { useLabel } from "@/ui/vocabulary";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";

const importsPath =
    "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/production/imports/";
const jobPath = `${importsPath}{job_id}/` as const;
type Job = components["schemas"]["ProductionImportOutput"];
type Answers = components["schemas"]["ImportAnswersInput"];
type Unit = NonNullable<Answers["unit"]>;
type Column = {
    column: string;
    non_empty?: number;
    samples?: string[];
    inferred_unit?: Unit;
    unit_choices: Unit[];
    example_producing_row: {
        raw: string;
        start: string;
        end: string;
        value: string;
    };
};
const counts = [
    "writable",
    "unchanged",
    "displaced_typed",
    "displaced_imported",
    "displaced_earlier_entered",
    "displaced_meter",
    "frozen_invalid",
    "night_zeroed",
    "daylight_rest_zeroed",
    "refused",
    "gap_intervals",
] as const;
const reasons = [
    "unreadable_timestamp",
    "unreadable_value",
    "formula_cell",
    "mixed_status",
    "invalid_status_or_source",
    "off_grid_timestamp",
    "timezone_mismatch",
    "ambiguous_local_time",
    "conflicting_duplicate",
    "interval_not_ended",
    "uncovered_capacity_date",
    "below_zero",
    "exceeds_capacity",
    "partial_interval_overlap",
] as const;
type Refusals = Partial<Record<(typeof reasons)[number], number>>;
type Progress = {
    days_done: number;
    days_total: number;
    written: number;
    unchanged: number;
    refused: number;
    gap_intervals: number;
    refused_by_reason?: Refusals;
};
type Review = Partial<Record<(typeof counts)[number], number>> & {
    column_options: Column[];
    questions: string[];
    column?: string;
    capacity_min_mw?: number;
    capacity_max_mw?: number;
    samples?: { raw: string; start: string; end: string; energy_mwh: number }[];
    refused_by_reason?: Refusals;
    warnings: (
        | "sun_offset_warning"
        | "timestamp_edge_sun_mismatch"
        | "plateau"
        | "sun_check_skipped"
    )[];
    offset_minutes?: number;
    file_basis?: Job["measurement_basis"];
    refusal_code?: string;
};
type Action =
    | { kind: "idle" | "choosing" | "uploading" | "posting" | "downloading" }
    | { kind: "error"; text: string }
    | { kind: "stale" };

function useReasons() {
    const locale = useLocale();
    const t = useTranslations("ProductionImport.reasons");
    return (totals: Refusals = {}) =>
        reasons
            .filter((key) => totals[key])
            .map(
                (key) =>
                    `${totals[key]?.toLocaleString(locale)} ${t(key).toLocaleLowerCase(locale)}`,
            )
            .join(", ");
}

function ImportStatus({ job }: { job: Job }) {
    const t = useTranslations("ProductionImport");
    const format = useFormat();
    const label = useLabel();
    const describe = useReasons();
    const progress = job.progress as Progress;
    const review = job.review as Review;
    const { written, unchanged, refused, gap_intervals: gaps } = progress;
    if (job.duplicate_of_existing && job.finished_at)
        return t("duplicate", {
            date: format.date(job.finished_at, job.timezone),
        });
    switch (job.status) {
        case "uploaded":
        case "analysing":
            return job.review_version > 1 ? t("updating") : t("reading");
        case "queued":
            return t("queued");
        case "writing":
            return t("writing", {
                done: progress.days_done,
                total: progress.days_total,
            });
        case "review":
            return t("ready");
        case "succeeded":
            return [
                written && t("success.written", { written }),
                unchanged && t("success.unchanged", { unchanged }),
                refused &&
                    t("success.refused", {
                        refused,
                        reasons: describe(progress.refused_by_reason),
                    }),
                gaps && t("success.gaps", { gaps }),
            ]
                .filter(Boolean)
                .join(" · ");
        case "refused": {
            const code = review.refusal_code;
            switch (code) {
                case "no_valid_rows":
                case "no_unit_fits":
                case "zero_power_ceiling":
                case "unsupported_interval":
                case "file_limits":
                    return t(code);
                case "sun_offset_exceeded":
                    return t(code, {
                        minutes: Math.abs(review.offset_minutes ?? 0),
                    });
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
        case "stopped":
            if (job.stop_reason === "attempts_exhausted" && !written)
                return t("failed");
            if (job.stop_reason === "revisions_changed" && !written)
                return t("entries_changed");
            return written ? t("stopped_partial", { written }) : t("stopped");
        case "expired":
        case "cancelled":
            return written
                ? t(`${job.status}_partial`, { written })
                : t(job.status);
    }
}

function ReviewImport({
    job,
    disabled,
    write,
    submit,
}: {
    job: Job;
    disabled: boolean;
    write: boolean;
    submit: (answers?: Answers) => void;
}) {
    const t = useTranslations("ProductionImport");
    const format = useFormat();
    const label = useLabel();
    const describe = useReasons();
    const review = job.review as Review;
    const locale = useLocale();
    const [answers, setAnswers] = useState<Answers>({
        review_version: job.review_version,
    });
    const {
        questions,
        column_options: columns,
        capacity_min_mw: min,
        capacity_max_mw: max,
    } = review;
    const pick = questions.includes("column");
    const column = pick
        ? columns.find((c) => c.column === answers.column)
        : (columns.find((c) => c.column === review.column) ?? columns[0]);
    const edge = questions.includes("timestamp_edge");
    const example = column?.example_producing_row;
    const units = job.display_units;
    const unit = job.file_unit || column?.inferred_unit;
    const asking = questions.length > 0;
    const impossible =
        column && !column.inferred_unit && !column.unit_choices.length && !unit;
    function local(value: string) {
        return value.includes("T") ? format.clock(value, job.timezone) : value;
    }
    return (
        <section aria-label={t("heading")} className="import-review">
            <h3>{t("heading")}</h3>
            <div className="fine">{job.file_name}</div>
            <dl className="import-facts">
                <div>
                    <dt>{t("facts.timezone")}</dt>
                    <dd>{job.timezone}</dd>
                </div>
                {job.interval_minutes && (
                    <div>
                        <dt>{t("facts.interval")}</dt>
                        <dd>
                            {t("minutes", { minutes: job.interval_minutes })}
                        </dd>
                    </div>
                )}
                <div>
                    <dt>{t("facts.basis")}</dt>
                    <dd>{label("MeasurementBasis", job.measurement_basis)}</dd>
                </div>
                {unit && (
                    <div>
                        <dt>{t("facts.file_unit")}</dt>
                        <dd>{unit}</dd>
                    </div>
                )}
                {min != null && (
                    <div>
                        <dt>{t("facts.capacity")}</dt>
                        <dd>
                            {format.recordedScaled(min, units.scale)}
                            {max != null &&
                                min !== max &&
                                `–${format.recordedScaled(max, units.scale)}`}{" "}
                            {units.power}
                        </dd>
                    </div>
                )}
            </dl>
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
            {review.warnings.map((key) => (
                <p className="notice" key={key}>
                    {t(key, { minutes: Math.abs(review.offset_minutes ?? 0) })}
                </p>
            ))}
            <dl className="import-counts">
                {counts.map((key) =>
                    review[key] ? (
                        <div key={key}>
                            <dt>{t(`counts.${key}`)}</dt>
                            <dd>{review[key]?.toLocaleString(locale)}</dd>
                        </div>
                    ) : null,
                )}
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
                            disabled={disabled || !write}
                            value={answers.column ?? ""}
                            onChange={(event) =>
                                setAnswers({
                                    review_version: job.review_version,
                                    column: event.target.value,
                                })
                            }
                        >
                            <option value="">—</option>
                            {columns.map((c) => (
                                <option key={c.column}>{c.column}</option>
                            ))}
                        </select>
                    </label>
                )}
                {asking && column?.non_empty && (
                    <p className="fine">
                        {t("rows", { count: column.non_empty })} ·{" "}
                        {column.samples?.join(" · ")}
                    </p>
                )}
                {impossible && <p role="alert">{t("no_unit_fits")}</p>}
                {edge && example?.raw && (
                    <fieldset disabled={disabled || !write}>
                        <legend>{t("edge")}</legend>
                        {(["start", "end"] as const).map((key) => {
                            const [start = "", end = ""] =
                                example[key].split("–");
                            return (
                                <label key={key} className="check-field">
                                    <input
                                        type="radio"
                                        name="timestamp_edge"
                                        required
                                        checked={answers.timestamp_edge === key}
                                        onChange={() =>
                                            setAnswers({
                                                ...answers,
                                                timestamp_edge: key,
                                            })
                                        }
                                    />
                                    {t(key, { raw: example.raw, start, end })}
                                </label>
                            );
                        })}
                    </fieldset>
                )}
                {asking &&
                    column &&
                    !unit &&
                    column.unit_choices.length > 0 && (
                        <fieldset disabled={disabled || !write}>
                            <legend>{t("unit")}</legend>
                            {column.unit_choices.map((choice) => (
                                <label key={choice} className="check-field">
                                    <input
                                        required
                                        name="unit"
                                        type="radio"
                                        checked={answers.unit === choice}
                                        onChange={() =>
                                            setAnswers({
                                                ...answers,
                                                unit: choice,
                                            })
                                        }
                                    />
                                    {choice}
                                </label>
                            ))}
                        </fieldset>
                    )}
                {write && !impossible && (
                    <button
                        type="submit"
                        className="button"
                        disabled={
                            disabled ||
                            !column ||
                            (edge && !answers.timestamp_edge) ||
                            (!unit && !answers.unit)
                        }
                    >
                        {asking ? t("actions.update") : t("actions.confirm")}
                    </button>
                )}
            </form>
        </section>
    );
}

function dismissed(key: string) {
    try {
        return localStorage.getItem(key);
    } catch {
        return null;
    }
}

export function ProductionImport({
    scope,
    current,
    onChanged,
}: {
    scope: PlantScope;
    current: boolean;
    onChanged: () => void;
}) {
    const t = useTranslations("ProductionImport");
    const language = useLocale();
    const { write } = useWorkspaceCapabilities();
    const storageKey = `pyracast.dismissedImport.${scope.plant_id}`;
    const [hidden, setHidden] = useState(() => dismissed(storageKey));
    const [action, setAction] = useState<Action>({ kind: "idle" });
    const reading = useApiQuery(importsPath, { path: scope });
    const { active, latest } = reading.data ?? {};
    const job = active ?? (String(latest?.id) === hidden ? null : latest);
    const previous = useRef<number | null>(null);
    const changed = useEffectEvent(onChanged);
    const reload = useEffectEvent(() => reading.retry());
    const working = ["uploading", "posting", "downloading"].includes(
        action.kind,
    );
    const polling = Boolean(active && active.status !== "review" && !working);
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
            if (
                [
                    "uploaded",
                    "analysing",
                    "review",
                    "queued",
                    "writing",
                ].includes(result.status)
            )
                reading.replace({ active: result, latest: latest ?? null });
            else {
                setHidden(null);
                reading.replace({ active: null, latest: result });
            }
            setAction({ kind: "idle" });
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
        void apply(api.post(importsPath, { path: scope, body }), true);
    }
    async function download(job_id: number) {
        setAction({ kind: "downloading" });
        try {
            const url = apiUrl(`${jobPath}refused.csv`, {
                path: { ...scope, job_id },
            });
            const { blob } = await sendDownload(url, "text/csv", language);
            const link = document.createElement("a");
            link.href = URL.createObjectURL(blob);
            link.download = "refused.csv";
            link.click();
            setTimeout(() => URL.revokeObjectURL(link.href), 1000);
            setAction({ kind: "idle" });
        } catch (error) {
            report(error);
        }
    }
    const path = job?.id ? { ...scope, job_id: job.id } : null;
    return (
        <div className="production-import" id="production-import">
            {reading.loading && <p role="status">{t("loading")}</p>}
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
                (action.kind === "stale" && job?.status === "review")) && (
                <p role="alert" className="notice error">
                    {action.kind === "stale" ? t("stale") : action.text}
                </p>
            )}
            {action.kind === "uploading" ? (
                <p role="status">{t("reading")}</p>
            ) : (
                job && (
                    <div className="import-panel">
                        <div role="status">
                            <ImportStatus job={job} />
                        </div>
                        {job.status === "review" && path && (
                            <ReviewImport
                                key={`${job.id}-${job.review_version}`}
                                job={job}
                                write={write}
                                disabled={working || Boolean(reading.error)}
                                submit={(answers) =>
                                    void apply(
                                        answers
                                            ? api.post(`${jobPath}answers/`, {
                                                  path,
                                                  body: answers,
                                              })
                                            : api.post(`${jobPath}confirm/`, {
                                                  path,
                                                  body: {
                                                      review_version:
                                                          job.review_version,
                                                  },
                                              }),
                                    )
                                }
                            />
                        )}
                        <div className="import-controls">
                            {job.has_refused_csv && path && (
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
                                <button
                                    type="button"
                                    className="button secondary"
                                    disabled={working}
                                    onClick={() =>
                                        void apply(
                                            api.post(`${jobPath}cancel/`, {
                                                path,
                                            }),
                                        )
                                    }
                                >
                                    {t("actions.cancel")}
                                </button>
                            )}
                            {!active && (
                                <button
                                    type="button"
                                    className="button secondary"
                                    onClick={() => {
                                        const id = String(job.id);
                                        setHidden(id);
                                        try {
                                            localStorage.setItem(
                                                storageKey,
                                                id,
                                            );
                                        } catch {
                                            return;
                                        }
                                    }}
                                >
                                    {t("actions.dismiss")}
                                </button>
                            )}
                        </div>
                    </div>
                )
            )}
            {write &&
                current &&
                !active &&
                reading.data &&
                !working &&
                (action.kind === "choosing" || action.kind === "error" ? (
                    <label className="field">
                        {t("hint")}
                        <span className="button secondary import-picker">
                            {t("choose")}
                            <input
                                type="file"
                                accept=".csv,.xlsx"
                                onChange={(e) => {
                                    const file = e.target.files?.[0];
                                    if (file) upload(file);
                                    e.target.value = "";
                                }}
                            />
                        </span>
                    </label>
                ) : (
                    <button
                        type="button"
                        className="button"
                        onClick={() => setAction({ kind: "choosing" })}
                    >
                        {t("choose")}
                    </button>
                ))}
        </div>
    );
}
