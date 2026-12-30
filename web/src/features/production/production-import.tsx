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
import { UnlicensedMeteringChecklist } from "@/features/plant/unlicensed-metering-checklist";
import { useCodeLabel, useLabel } from "@/ui/vocabulary";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";
import { SunriseTest } from "./sunrise-test";
import type { TimestampEdge } from "./sunrise-test-model";

const importsPath =
    "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/production/imports/";
const jobPath = `${importsPath}{job_id}/` as const;
type Job = components["schemas"]["ProductionImportOutput"];
type Answers = components["schemas"]["ImportAnswersInput"];
type Review = Job["review"];
type RefusalCode = NonNullable<Review["refusal_code"]>;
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
type Action =
    | { kind: "idle" | "uploading" | "posting" | "downloading" }
    | { kind: "error"; text: string }
    | { kind: "stale"; jobId: number; version: number };

function useReasons() {
    const locale = useLocale();
    const reason = useCodeLabel("ProductionImport.reasons");
    return (totals: Review["refused_by_reason"] = {}) =>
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
    { first_days, days }: NonNullable<Review["mixed_days"]>,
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
        offset: formatSignedOffset(offset_minutes ?? 0, format),
        periods:
            offset_periods
                ?.map(
                    ({ first_day, last_day }) =>
                        `${format.longDay(first_day)} – ${format.longDay(last_day)}`,
                )
                .join(", ") ?? "none",
    };
}

function useRefusal() {
    const t = useTranslations("ProductionImport");
    const format = useFormat();
    const label = useLabel();
    return ({ review, measurement_basis }: Job, code: RefusalCode): string => {
        switch (code) {
            case "column_without_heading":
            case "empty_file":
            case "file_limits":
            case "formula_column":
            case "no_production_column":
            case "no_times":
            case "no_unit_fits":
            case "no_valid_rows":
            case "repeated_heading":
            case "sheets_differ":
            case "unreadable_file":
            case "zero_power_ceiling":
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
                              measurement_basis,
                          ),
                      })
                    : t("refused");
        }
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
    const refusal = useRefusal();
    const describe = useReasons();
    const { progress } = job;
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
                done: progress.days_done ?? 0,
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
            const code = job.review.refusal_code;
            // A stored review or a newer server can name a cause this page does not know.
            return (code && refusal(job, code)) ?? t("read_error");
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

function FoundSensors({
    sensors,
}: {
    sensors: NonNullable<Review["sensors"]>;
}) {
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

function formatSignedOffset(
    minutes: number,
    format: ReturnType<typeof useFormat>,
): string {
    return minutes === 0 ? "0" : format.signed(minutes, 0);
}

function EdgeReadings({
    example,
    unit,
    savedEdge,
    mismatch,
    write,
    disabled,
    onSwitch,
}: {
    example:
        | NonNullable<Review["column_options"]>[number]["example_producing_row"]
        | undefined;
    unit: string | undefined;
    savedEdge: TimestampEdge;
    mismatch: boolean;
    write: boolean;
    disabled: boolean;
    onSwitch: (next: TimestampEdge) => void;
}) {
    const t = useTranslations("ProductionImport");
    const hasExample = Boolean(example?.raw && example.start && example.end);
    const reading = example?.value
        ? ` (${unit ? `${example.value} ${unit}` : example.value})`
        : "";
    const question =
        hasExample && example?.raw
            ? t("edge_example_question", { raw: example.raw, reading })
            : t("edge");
    const betterEdge: TimestampEdge | null = mismatch
        ? savedEdge === "start"
            ? "end"
            : "start"
        : null;
    return (
        <div
            className="import-panel"
            data-testid="timestamp-edge-readings"
            style={{ background: "var(--white)" }}
        >
            <strong>{question}</strong>
            <div
                style={{
                    display: "grid",
                    gap: "var(--space-2)",
                    gridTemplateColumns:
                        "repeat(auto-fit, minmax(min(100%, 7.5rem), 1fr))",
                }}
            >
                {(["start", "end"] as const).map((key) => {
                    const selected = savedEdge === key;
                    const recommended = betterEdge === key;
                    const range = hasExample ? example?.[key] : undefined;
                    const note = selected
                        ? t("edge_selected")
                        : recommended
                          ? t("edge_closer")
                          : null;
                    const body = (
                        <>
                            {range && (
                                <strong style={{ overflowWrap: "anywhere" }}>
                                    {range}
                                </strong>
                            )}
                            <span className="fine">{t(key)}</span>
                            {note && (
                                <b
                                    style={{
                                        fontSize: 12,
                                        color: `var(${recommended ? "--amber-755" : "--forest"})`,
                                    }}
                                >
                                    {note}
                                </b>
                            )}
                        </>
                    );
                    const boxStyle = {
                        display: "grid",
                        alignContent: "start",
                        gap: "var(--space-0-5)",
                        minHeight: 44,
                        padding: "var(--space-2)",
                        border: `1px solid var(${selected ? "--forest" : recommended ? "--amber-684" : "--line"})`,
                        borderRadius: 10,
                        background: `var(${selected ? "--teal-65" : "--surface"})`,
                        textAlign: "left" as const,
                        opacity: write && disabled ? 0.6 : undefined,
                        cursor: write && !disabled ? "pointer" : "default",
                    };
                    return write ? (
                        <button
                            key={key}
                            type="button"
                            style={boxStyle}
                            aria-pressed={selected}
                            disabled={disabled}
                            onClick={() => !selected && onSwitch(key)}
                        >
                            {body}
                        </button>
                    ) : (
                        <div
                            key={key}
                            style={boxStyle}
                            data-selected={selected || undefined}
                        >
                            {body}
                        </div>
                    );
                })}
            </div>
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
    const locale = useLocale();
    const { review } = job;
    const {
        questions = [],
        column_options: columns = [],
        warnings = [],
        period,
    } = review;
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
        : review.column
          ? columns.find((c) => c.column === review.column)
          : columns.length === 1
            ? columns[0]
            : undefined;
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
    const savedEdge =
        review.timestamp_edge === "start" || review.timestamp_edge === "end"
            ? review.timestamp_edge
            : undefined;
    const selectedEdge = edge ? answers.timestamp_edge : savedEdge;
    const daylightSample = review.daylight_sample;
    const explicitBounds = Boolean(daylightSample?.explicit);
    const showResolvedEdgeReadings = Boolean(
        !asking && savedEdge && !explicitBounds,
    );
    const hasMismatch = warnings.includes("timestamp_edge_sun_mismatch");
    const hasServerOffset =
        typeof review.offset_minutes === "number" &&
        Number.isFinite(review.offset_minutes);
    const sunriseSelect =
        daylightSample && !explicitBounds && write && edge
            ? (next: TimestampEdge) => set({ timestamp_edge: next })
            : undefined;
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
            {warnings
                .filter(
                    (key) =>
                        !(
                            showResolvedEdgeReadings &&
                            savedEdge &&
                            key === "timestamp_edge_sun_mismatch"
                        ),
                )
                .map((key) => (
                    <p
                        className="notice"
                        key={key}
                        data-testid={
                            key === "sun_offset_warning" && hasServerOffset
                                ? "import-daylight-offset"
                                : undefined
                        }
                    >
                        {t(key, timeShift(review, format))}
                    </p>
                ))}
            {hasServerOffset && !warnings.includes("sun_offset_warning") && (
                <p className="fine" data-testid="import-daylight-offset">
                    {t("daylight_offset", timeShift(review, format))}
                </p>
            )}
            {showResolvedEdgeReadings && savedEdge && (
                <EdgeReadings
                    example={example}
                    unit={unit}
                    savedEdge={savedEdge}
                    mismatch={hasMismatch}
                    write={write}
                    disabled={locked}
                    onSwitch={(next) =>
                        submit({
                            review_version: job.review_version,
                            timestamp_edge: next,
                        })
                    }
                />
            )}
            {daylightSample && (
                <SunriseTest
                    sample={daylightSample}
                    job={job}
                    edge={selectedEdge}
                    disabled={locked}
                    onSelect={sunriseSelect}
                />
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
                        {column.samples.join(" · ")}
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
    const inFlight = useRef(false);
    const [action, setAction] = useState<Action>({ kind: "idle" });
    const [verifying, setVerifying] = useState(false);
    const working = BUSY.has(action.kind);
    const reading = useApiQuery(
        importsPath,
        { path: scope },
        { pauseAutomaticRefresh: working || verifying },
    );
    const { active, latest } = reading.data ?? {};
    const job = active ?? (String(latest?.id) === hidden ? null : latest);
    const reviewing = job?.status === "review";
    const held = awaitsApproval && job?.status === "queued";
    // A value being typed stays in view, and so does the day for a reader who cannot answer the review.
    const dayShown = !reviewing || editing || !write;
    const previous = useRef<number | null>(null);
    const changed = useEffectEvent(onChanged);
    const reload = useEffectEvent(() => reading.retry());
    const polling = Boolean(
        active && !reviewing && !held && !working && !verifying,
    );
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
    async function report(
        error: unknown,
        staleTarget?: { jobId: number; version: number },
    ) {
        const code = error instanceof ApiError ? error.code : null;
        setAction(
            code === "production_import_stale_review" && staleTarget
                ? {
                      kind: "stale",
                      jobId: staleTarget.jobId,
                      version: staleTarget.version,
                  }
                : {
                      kind: "error",
                      text:
                          code === "production_import_in_progress"
                              ? t("busy")
                              : displayMessage(error, t("failed")),
                  },
        );
        setVerifying(true);
        try {
            await reading.reload();
        } catch {
            // reading.error keeps confirmation disabled until a fresh read succeeds.
        } finally {
            setVerifying(false);
        }
    }
    async function apply(
        request: () => Promise<Job>,
        {
            uploading = false,
            staleTarget,
        }: {
            uploading?: boolean;
            staleTarget?: { jobId: number; version: number };
        } = {},
    ) {
        if (inFlight.current) return;
        inFlight.current = true;
        setAction({ kind: uploading ? "uploading" : "posting" });
        try {
            const result = await request();
            if (OPEN.has(result.status))
                reading.replace({ active: result, latest: latest ?? null });
            else {
                setHidden(null);
                reading.replace({ active: null, latest: result });
            }
            setAction({ kind: "idle" });
            if (awaitsApproval) onChanged();
        } catch (error) {
            await report(error, staleTarget);
        } finally {
            inFlight.current = false;
        }
    }
    function upload(file: File) {
        const problem = /\.xls$/i.test(file.name)
            ? "old"
            : !/\.(?:xlsx|csv|txt)$/i.test(file.name)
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
        void apply(() => api.post(importsPath, { path: scope, body }), {
            uploading: true,
        });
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
            void report(error);
        }
    }
    const path = job?.id ? { ...scope, job_id: job.id } : null;
    const running =
        job?.status === "writing" || (job?.status === "queued" && !held);
    const progress = job?.progress;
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
                        void apply(() =>
                            api.post(`${jobPath}cancel/`, { path }),
                        )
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
                (action.kind === "stale" &&
                    reviewing &&
                    action.jobId === job?.id &&
                    action.version === job?.review_version)) && (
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
                                disabled={
                                    working ||
                                    verifying ||
                                    Boolean(reading.error) ||
                                    (action.kind === "stale" &&
                                        action.jobId === job.id &&
                                        action.version === job.review_version)
                                }
                                submit={(answers) =>
                                    void apply(
                                        () =>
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
                                        {
                                            staleTarget: {
                                                jobId: job.id,
                                                version: job.review_version,
                                            },
                                        },
                                    )
                                }
                                addSensorsOnly={() =>
                                    void apply(
                                        () =>
                                            api.post(`${jobPath}confirm/`, {
                                                path,
                                                body: {
                                                    review_version:
                                                        job.review_version,
                                                    sensors_only: true,
                                                },
                                            }),
                                        {
                                            staleTarget: {
                                                jobId: job.id,
                                                version: job.review_version,
                                            },
                                        },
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
                    {plant.needsUnlicensedFile && (
                        <UnlicensedMeteringChecklist showPeriod />
                    )}
                    <input
                        ref={picker}
                        hidden
                        type="file"
                        accept=".csv,.txt,.xlsx"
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
