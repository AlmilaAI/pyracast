import type { Forecast, PlantScope } from "@/lib/api";
import { ApiError } from "@/lib/api/errors";
import {
    decimalMark,
    formatEditableStored,
    type HourlyPolicy,
} from "@/lib/format/number";
import { groupByElapsedHour, localDayBoundsMs } from "@/lib/intervals";
import type { components } from "@/lib/schema";
import type { DisplayUnits } from "@/ui/plant-units";
import type { Vocabulary } from "@/lib/vocabulary";
import { planHours, planMwhPolicy } from "../day-forecast";

export type FiledPlanStatus = components["schemas"]["FiledPlanStatusOutput"];
export type FiledPlanConfirmInput =
    components["schemas"]["FiledPlanConfirmInput"];
type CopiedFigureInput = components["schemas"]["CopiedFigureInput"];

export type FiledPlanParseError =
    "blank" | "negative" | "too_many_decimals" | "invalid";

export type FiledPlanParseResult =
    | { ok: true; canonical: string; normalized6: string }
    | { ok: false; reason: FiledPlanParseError };

type FiledPlanSeedHour = {
    start: string;
    end: string;
    sunlit: boolean;
    value: string;
    canonical: string | null;
    normalized6: string | null;
};

export type FiledPlanSeed = {
    kind: "forecast" | "trial";
    trialChoiceSummary: string | null;
    hours: FiledPlanSeedHour[];
    seedComplete: boolean;
    copiedFigure: CopiedFigureInput | null;
};

export type FiledPlanOpenInput = {
    contextKey: string;
    owner: string;
    scope: PlantScope;
    date: string;
    today: string;
    timezone: string;
    locale: string;
    displayUnits: DisplayUnits;
    measurementBasis?: Vocabulary["MeasurementBasis"];
    staleBasisMismatch?: boolean;
    forecast: Forecast;
    trial: { planText: string | null; choiceSummary: string } | null;
};

export type FiledPlanOpenSnapshot = Omit<
    FiledPlanOpenInput,
    "forecast" | "trial"
> & {
    source: FiledPlanSeed;
};

export type FiledPlanHydrationMode = "seed" | "edit" | "basis_changed";

export type FiledPlanHydration = {
    mode: FiledPlanHydrationMode;
    values: string[];
    expectedRevision: number;
    preservedDeclaredFiledAt: string | null;
    server: FiledPlanStatus;
};

export type FiledPlanSubmissionBuild =
    | {
          ok: true;
          body: FiledPlanConfirmInput;
      }
    | {
          ok: false;
          firstInvalidIndex: number;
          errors: Record<number, FiledPlanParseError>;
      };

const FIGURE_STAMP_RE = /^[0-9a-f]{16}$/;
const MAX_INTEGER_DIGITS = 9;
const MAX_FRACTION_DIGITS = 6;
const TRIAL_DECIMAL_RE = /^\d+(?:[.,]\d+)?$/;

function normalizeDecimal6(canonical: string): string {
    const [intRaw = "0", fracRaw = ""] = canonical.split(".");
    const intPart = intRaw.replace(/^0+(?=\d)/, "") || "0";
    return `${intPart}.${fracRaw.padEnd(MAX_FRACTION_DIGITS, "0").slice(0, MAX_FRACTION_DIGITS)}`;
}

export function parseFiledPlanMwh(
    raw: string,
    locale: string,
): FiledPlanParseResult {
    const trimmed = raw.trim();
    if (!trimmed) return { ok: false, reason: "blank" };
    if (trimmed.startsWith("-") || trimmed.startsWith("−")) {
        return { ok: false, reason: "negative" };
    }
    const sep = decimalMark(locale);
    const pattern = sep === "," ? /^\d+(?:,\d+)?$/ : /^\d+(?:\.\d+)?$/;
    if (!pattern.test(trimmed)) return { ok: false, reason: "invalid" };
    const [intRaw = "0", fracRaw = ""] = trimmed.split(sep);
    if (fracRaw.length > MAX_FRACTION_DIGITS) {
        return { ok: false, reason: "too_many_decimals" };
    }
    const intPart = intRaw.replace(/^0+(?=\d)/, "") || "0";
    if (intPart.length > MAX_INTEGER_DIGITS) {
        return { ok: false, reason: "invalid" };
    }
    const canonical = fracRaw ? `${intPart}.${fracRaw}` : intPart;
    const numeric = Number(canonical);
    if (!Number.isFinite(numeric) || numeric < 0) {
        return { ok: false, reason: "invalid" };
    }
    return {
        ok: true,
        canonical,
        normalized6: normalizeDecimal6(canonical),
    };
}

function emptyDayHours(date: string, timezone: string): FiledPlanSeedHour[] {
    const [dayStartMs, dayEndMs] = localDayBoundsMs(date, timezone);
    return groupByElapsedHour<never>([], {
        dayStartMs,
        dayEndMs,
        startOf: () => 0,
        includeEmptyHours: true,
    }).map((bucket) => ({
        start: new Date(bucket.startMs).toISOString(),
        end: new Date(bucket.endMs).toISOString(),
        sunlit: true,
        value: "",
        canonical: null,
        normalized6: null,
    }));
}

function verifiableCopiedFigure(
    forecast: Forecast,
    seedComplete: boolean,
    copiedFromTrial: boolean,
): CopiedFigureInput | null {
    if (!seedComplete) return null;
    const forecastId = forecast.selection?.forecast_id;
    const stamp = forecast.figure_stamp;
    const asOf = forecast.as_of;
    if (
        typeof forecastId !== "number" ||
        !Number.isInteger(forecastId) ||
        forecastId < 1 ||
        typeof stamp !== "string" ||
        !FIGURE_STAMP_RE.test(stamp) ||
        typeof asOf !== "string" ||
        !Number.isFinite(Date.parse(asOf))
    ) {
        return null;
    }
    return {
        forecast_id: forecastId,
        figure_stamp: stamp,
        copied_at: asOf,
        copied_from_trial: copiedFromTrial,
    };
}

export function buildFiledPlanSeed({
    forecast,
    displayUnits,
    locale,
    trial,
}: {
    forecast: Forecast;
    displayUnits: HourlyPolicy;
    locale: string;
    trial: { planText: string | null; choiceSummary: string } | null;
}): FiledPlanSeed {
    if (trial) {
        const base = emptyDayHours(forecast.date, forecast.timezone);
        const sep = decimalMark(locale);
        const lines =
            trial.planText != null ? trial.planText.split(/\r?\n/) : null;
        if (lines && lines.length === base.length) {
            let complete = true;
            const hours = base.map((slot, index) => {
                const line = lines[index]!.trim();
                if (!TRIAL_DECIMAL_RE.test(line)) {
                    complete = false;
                    return slot;
                }
                const canonicalRaw = line.replace(",", ".");
                const parsed = parseFiledPlanMwh(
                    canonicalRaw.replace(".", sep),
                    locale,
                );
                if (!parsed.ok) {
                    complete = false;
                    return slot;
                }
                return {
                    ...slot,
                    value: parsed.canonical.replace(".", sep),
                    canonical: parsed.canonical,
                    normalized6: parsed.normalized6,
                };
            });
            return {
                kind: "trial",
                trialChoiceSummary: trial.choiceSummary,
                hours,
                seedComplete: complete,
                copiedFigure: verifiableCopiedFigure(forecast, complete, true),
            };
        }
        return {
            kind: "trial",
            trialChoiceSummary: trial.choiceSummary,
            hours: base,
            seedComplete: false,
            copiedFigure: null,
        };
    }

    const seeded = planHours(forecast, displayUnits, locale);
    const hours: FiledPlanSeedHour[] = seeded.length
        ? seeded.map((hour) => ({
              ...hour,
              normalized6:
                  hour.canonical === null
                      ? null
                      : normalizeDecimal6(hour.canonical),
          }))
        : emptyDayHours(forecast.date, forecast.timezone);
    const seedComplete =
        seeded.length > 0 && hours.every((hour) => hour.canonical !== null);
    return {
        kind: "forecast",
        trialChoiceSummary: null,
        hours,
        seedComplete,
        copiedFigure: verifiableCopiedFigure(forecast, seedComplete, false),
    };
}

export function hydrateFiledPlanFromStatus({
    server,
    snapshot,
}: {
    server: FiledPlanStatus;
    snapshot: FiledPlanOpenSnapshot;
}): FiledPlanHydration {
    const basisMismatch =
        server.status === "confirmed" &&
        snapshot.measurementBasis != null &&
        server.measurement_basis != null &&
        server.measurement_basis !== snapshot.measurementBasis;

    if (server.status === "confirmed" && !basisMismatch) {
        const mwhMinDecimals = planMwhPolicy(
            snapshot.displayUnits,
        ).hourly_decimals;
        const byStart = new Map(
            server.hours.map((hour) => [
                Date.parse(hour.starts_at),
                hour.energy_mwh,
            ]),
        );
        const values = snapshot.source.hours.map((slot) => {
            const match = byStart.get(Date.parse(slot.start));
            return match === undefined
                ? ""
                : formatEditableStored(
                      snapshot.locale,
                      match,
                      1,
                      mwhMinDecimals,
                      MAX_FRACTION_DIGITS,
                  );
        });
        return {
            mode: "edit",
            values,
            expectedRevision: server.revision,
            preservedDeclaredFiledAt: server.declared_filed_at ?? null,
            server,
        };
    }

    if (server.status === "confirmed" && basisMismatch) {
        return {
            mode: "basis_changed",
            values: snapshot.source.hours.map((hour) => hour.value),
            expectedRevision: server.revision,
            preservedDeclaredFiledAt: server.declared_filed_at ?? null,
            server,
        };
    }

    return {
        mode: "seed",
        values: snapshot.source.hours.map((hour) => hour.value),
        expectedRevision: server.revision,
        preservedDeclaredFiledAt: null,
        server,
    };
}

export function buildFiledPlanSubmission({
    values,
    snapshot,
    expectedRevision,
    preservedDeclaredFiledAt,
    mode,
}: {
    values: readonly string[];
    snapshot: FiledPlanOpenSnapshot;
    expectedRevision: number;
    preservedDeclaredFiledAt: string | null;
    mode: FiledPlanHydrationMode;
}): FiledPlanSubmissionBuild {
    const errors: Record<number, FiledPlanParseError> = {};
    let firstInvalidIndex = -1;
    const parsed: { canonical: string; normalized6: string }[] = [];

    for (let i = 0; i < snapshot.source.hours.length; i++) {
        const result = parseFiledPlanMwh(values[i] ?? "", snapshot.locale);
        if (!result.ok) {
            errors[i] = result.reason;
            if (firstInvalidIndex === -1) firstInvalidIndex = i;
        } else {
            parsed.push(result);
        }
    }
    if (firstInvalidIndex !== -1) {
        return { ok: false, firstInvalidIndex, errors };
    }

    const intactSeed =
        mode === "seed" &&
        snapshot.source.copiedFigure !== null &&
        parsed.every(
            (item, index) =>
                item.normalized6 === snapshot.source.hours[index]?.normalized6,
        );

    const action: FiledPlanConfirmInput["action"] = intactSeed
        ? "copied_forecast"
        : "entered_values";

    const body: FiledPlanConfirmInput = {
        target_date: snapshot.date,
        action,
        expected_revision: expectedRevision,
        ...(preservedDeclaredFiledAt != null
            ? { declared_filed_at: preservedDeclaredFiledAt }
            : {}),
        hours: snapshot.source.hours.map((slot, index) => ({
            starts_at: slot.start,
            energy_mwh: parsed[index]!.canonical,
        })),
        ...(intactSeed && snapshot.source.copiedFigure
            ? { copied_figure: snapshot.source.copiedFigure }
            : {}),
    };

    return { ok: true, body };
}

export function extractConflictCurrent(error: unknown): FiledPlanStatus | null {
    if (
        !(error instanceof ApiError) ||
        error.status !== 409 ||
        error.code !== "filed_plan_conflict"
    ) {
        return null;
    }
    const body = error.body;
    if (!body || typeof body !== "object" || !("current" in body)) return null;
    const current = (body as { current?: unknown }).current;
    if (
        !current ||
        typeof current !== "object" ||
        typeof (current as { status?: unknown }).status !== "string" ||
        typeof (current as { revision?: unknown }).revision !== "number" ||
        !Array.isArray((current as { hours?: unknown }).hours)
    ) {
        return null;
    }
    return current as FiledPlanStatus;
}

function sameInstant(
    a: string | null | undefined,
    b: string | null | undefined,
): boolean {
    if (a == null && b == null) return true;
    if (a == null || b == null) return false;
    return Date.parse(a) === Date.parse(b);
}

function hoursMatchBody(
    server: FiledPlanStatus,
    body: FiledPlanConfirmInput,
): boolean {
    if (server.hours.length !== body.hours.length) return false;
    const byStart = new Map(
        server.hours.map((hour) => [
            Date.parse(hour.starts_at),
            formatEditableStored("en", hour.energy_mwh, 1, 6, 6),
        ]),
    );
    return body.hours.every(
        (hour) =>
            byStart.get(Date.parse(hour.starts_at)) ===
            normalizeDecimal6(hour.energy_mwh),
    );
}

export function statusMatchesSubmission({
    server,
    body,
    expectedBasis,
}: {
    server: FiledPlanStatus;
    body: FiledPlanConfirmInput;
    expectedBasis?: Vocabulary["MeasurementBasis"];
}): boolean {
    if (server.status !== "confirmed") return false;
    const expectedRevision = body.expected_revision ?? 0;
    if (server.revision <= expectedRevision) return false;
    if (expectedBasis != null && server.measurement_basis !== expectedBasis) {
        return false;
    }
    if (
        body.declared_filed_at !== undefined &&
        !sameInstant(server.declared_filed_at, body.declared_filed_at)
    ) {
        return false;
    }
    return hoursMatchBody(server, body);
}

export function formatDraftTotalMwh(
    values: readonly string[],
    locale: string,
): string | null {
    let microTotal = 0n;
    for (const raw of values) {
        const parsed = parseFiledPlanMwh(raw, locale);
        if (!parsed.ok) return null;
        const [intPart = "0", fracPart = "000000"] =
            parsed.normalized6.split(".");
        microTotal += BigInt(intPart + fracPart);
    }
    const digits = microTotal.toString().padStart(MAX_FRACTION_DIGITS + 1, "0");
    const split = digits.length - MAX_FRACTION_DIGITS;
    const literal =
        `${digits.slice(0, split)}.${digits.slice(split)}` as Intl.StringNumericLiteral;
    return new Intl.NumberFormat(locale, {
        minimumFractionDigits: 3,
        maximumFractionDigits: 3,
        roundingMode: "halfExpand",
    }).format(literal);
}
