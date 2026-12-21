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
import { useFormat } from "@/lib/format/use-format";
import type { components } from "@/lib/schema";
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
type Refusals = Record<string, number>;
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
    period?: { first_day: string; last_day: string; days: number };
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
        case "writing":
            if (job.status === "queued" && !progress.days_done)
                return t("queued");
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
            if (job.stop_reason === "attempts_exhausted")
                return written ? t("failed_partial", { written }) : t("failed");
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
    children,
}: {
    children: ReactNode;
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
    const {
        questions,
        column_options: columns,
        period,
        capacity_min_mw: min,
        capacity_max_mw: max,
    } = review;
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
                {asking && !!column?.non_empty && (
                    <p className="fine">
                        {t("rows", { count: column.non_empty })} ·{" "}
                        {column.samples?.join(" · ")}
                    </p>
                )}
                {impossible && <p role="alert">{t("no_unit_fits")}</p>}
                {edge && column && (
                    <fieldset disabled={disabled || !write}>
                        <legend>{t("edge")}</legend>
                        {(["start", "end"] as const).map((key) => (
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
                <div className="import-controls">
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
                            {asking
                                ? t("actions.update")
                                : t("actions.confirm")}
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
                            onClick={() => dialog.current?.close()}
                        >
                            {t("actions.keep")}
                        </button>
                        <button
                            type="button"
                            className="button danger"
                            disabled={disabled}
                            onClick={() => {
                                dialog.current?.close();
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
    const picker = useRef<HTMLInputElement>(null);
    const section = useRef<HTMLDivElement>(null);
    const trigger = useRef<HTMLButtonElement>(null);
    const pendingHash = useRef(true);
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
        const focusImport = () => {
            if (window.location.hash !== "#production-import") return;
            const target = trigger.current ?? section.current;
            target?.scrollIntoView({ block: "center" });
            target?.focus({ preventScroll: true });
            pendingHash.current = false;
        };
        const onHash = () => {
            if (window.location.hash === "#production-import") {
                pendingHash.current = true;
                focusImport();
            }
        };
        if (
            pendingHash.current &&
            window.location.hash === "#production-import"
        ) {
            if (reading.loading)
                section.current?.scrollIntoView({ block: "center" });
            else focusImport();
        }
        window.addEventListener("hashchange", onHash);
        return () => window.removeEventListener("hashchange", onHash);
    }, [reading.loading]);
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
    const running = job?.status === "writing" || job?.status === "queued";
    const progress = job?.progress as Progress | undefined;
    const controls = job && (
        <>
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
                        try {
                            localStorage.setItem(storageKey, id);
                        } catch {
                            return;
                        }
                    }}
                >
                    {t("actions.dismiss")}
                </button>
            )}
        </>
    );
    return (
        <div
            ref={section}
            tabIndex={-1}
            className="production-import"
            id="production-import"
        >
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
                        <div role="status" id="import-status">
                            <ImportStatus job={job} />
                        </div>
                        {running && progress && (
                            <>
                                <progress
                                    aria-labelledby="import-status"
                                    value={progress.days_done}
                                    max={progress.days_total}
                                />
                                <div>{t("continues")}</div>
                            </>
                        )}
                        {job.status === "review" && path ? (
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
                            >
                                {controls}
                            </ReviewImport>
                        ) : (
                            <div className="import-controls">{controls}</div>
                        )}
                    </div>
                )
            )}
            {(job?.status === "review" || running) && (
                <div className="notice">{t("editWarning")}</div>
            )}
            {write && current && !active && reading.data && !working && (
                <>
                    <button
                        ref={trigger}
                        type="button"
                        className="button"
                        aria-describedby="import-hint import-requirements"
                        onClick={() => picker.current?.click()}
                    >
                        {t("choose")}
                    </button>
                    <span id="import-hint" className="fine">
                        {t("hint")}
                    </span>
                    <span id="import-requirements" className="fine">
                        {t("requirements")}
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
}
