import {
    formatEditableHourly,
    roundedEnergy,
    type HourlyPolicy,
} from "@/lib/format/number";
import rawSample from "./sample-data.json";

export type SampleHour = {
    hour: number;
    clock: string;
    span: string;
    energyMwh: number | null;
    sunlit: boolean;
    formattedTr: string;
};

export type PasteLocaleChoice = "auto" | "tr" | "en";

export type ValidationStatus =
    "empty" | "exact" | "rounding" | "ambiguous" | "mismatch";

type ValidationIssueKind =
    | "empty"
    | "exact"
    | "header_row"
    | "row_count"
    | "invalid_cell"
    | "negative_value"
    | "row_shift"
    | "scaling_1000x"
    | "decimal_separator"
    | "rounding_drift"
    | "ambiguous_locale"
    | "value_mismatch";

type RowDiff = {
    hour: number;
    clock: string;
    expectedTr: string;
    pastedRaw: string;
    status: "match" | "rounding" | "separator" | "mismatch";
    note: string;
};

export type ValidationResult = {
    status: ValidationStatus;
    primaryIssue: ValidationIssueKind;
    matchedCount: number;
    totalExpected: number;
    rowCount: number;
    headline: string;
    detail: string;
    headerRowDetected: string | null;
    multiColumnExtracted: boolean;
    comparedColumn: number | null;
    skippedRightColumns: number;
    needsLocaleConfirmation: boolean;
    ambiguousExample: { clock: string; raw: string; expectedTr: string } | null;
    shiftDirection: -1 | 1 | null;
    roundingStep: 0.1 | 0.01 | null;
    diffs: RowDiff[];
};

const TR_HOURLY_POLICY: HourlyPolicy = {
    scale: 1,
    hourly_decimals: 3,
};

const EXACT_EPSILON = 1e-9;

export const SAMPLE_XLSX_PATH = "/samples/pyracast-ornek-tahmin.xlsx";
export const SAMPLE_XLSX_FILENAME = "pyracast-ornek-tahmin.xlsx";

export const SAMPLE_CAVEAT =
    "Örnek sentetik santral verisidir; TPYS kabul garantisi vermez, kendi şablonunuzla format uyumluluğunu doğrular.";

const TR_ACCUSATIVE_SUFFIX: readonly string[] = [
    "ı",
    "i",
    "si",
    "ü",
    "ü",
    "i",
    "sı",
    "si",
    "i",
    "u",
    "u",
    "i",
    "si",
    "ü",
    "ü",
    "i",
    "sı",
    "si",
    "i",
    "u",
    "si",
    "i",
    "si",
    "ü",
    "ü",
];

function formatCountAccusativeTr(count: number): string {
    const suffix = TR_ACCUSATIVE_SUFFIX[count] ?? "ü";
    return `${count}'${suffix}`;
}

function padHour(hour: number): string {
    return `${String(hour).padStart(2, "0")}:00`;
}

function formatMwhTr(value: number, decimals = 3): string {
    return formatEditableHourly("tr", value, {
        scale: 1,
        hourly_decimals: decimals,
    });
}

function isExactMwh(actual: number, expected: number): boolean {
    return Math.abs(actual - expected) <= EXACT_EPSILON;
}

export const SAMPLE_HOURS: readonly SampleHour[] = rawSample.hourlyMwh.map(
    (value, hour) => {
        const sunlit =
            hour >= rawSample.daylightStartHour &&
            hour < rawSample.daylightEndHour;
        return {
            hour,
            clock: padHour(hour),
            span: `${padHour(hour)}–${padHour(hour + 1)}`,
            energyMwh: value,
            sunlit,
            formattedTr: formatEditableHourly("tr", value, TR_HOURLY_POLICY),
        };
    },
);

const DAILY_TOTAL_MWH = SAMPLE_HOURS.reduce(
    (sum, item) => sum + (item.energyMwh ?? 0),
    0,
);

export const SAMPLE_PLANT = {
    plantName: rawSample.plantName,
    workspaceName: rawSample.workspaceName,
    capacityDcMw: rawSample.capacityDcMw,
    capacityAcMw: rawSample.capacityAcMw,
    date: rawSample.date,
    dateLabelTr: rawSample.dateLabelTr,
    timezone: rawSample.timezone,
    daylightStartHour: rawSample.daylightStartHour,
    daylightEndHour: rawSample.daylightEndHour,
    dailyTotalMwh: DAILY_TOTAL_MWH,
    dailyTotalLabelTr: formatMwhTr(DAILY_TOTAL_MWH, 2),
    peakMwh: Math.max(...rawSample.hourlyMwh),
} as const;

/**
 * Mirrors planColumn() in web/src/features/forecast/day-forecast.ts:
 * 24 hourly MWh values (`00:00`–`23:00` plant time) or null when any sunlit hour is missing.
 */
export function buildPlanColumn(hours: readonly SampleHour[]): string | null {
    if (hours.length !== 24) return null;
    const lines: string[] = [];
    for (const hour of hours) {
        if (hour.energyMwh === null && hour.sunlit) return null;
        lines.push(
            formatEditableHourly("tr", hour.energyMwh ?? 0, TR_HOURLY_POLICY),
        );
    }
    return lines.join("\n");
}

export const SAMPLE_PLAN_COLUMN: string = buildPlanColumn(SAMPLE_HOURS) ?? "";

export const QUICK_TEST_CASES = {
    exact: SAMPLE_PLAN_COLUMN,
    decimalSwap: SAMPLE_HOURS.map((h) =>
        h.hour === 10 ? h.formattedTr.replace(",", ".") : h.formattedTr,
    ).join("\n"),
    rowShift: [
        "0,000",
        ...SAMPLE_HOURS.slice(0, 23).map((h) => h.formattedTr),
    ].join("\n"),
    scaling1000x: SAMPLE_HOURS.map((h) =>
        String(Math.round((h.energyMwh ?? 0) * 1000)),
    ).join("\n"),
    rounding01: SAMPLE_HOURS.map((h) =>
        formatMwhTr(roundedEnergy(h.energyMwh ?? 0, 1, 1), 1),
    ).join("\n"),
} as const;

type NumericCell = {
    kind: "number";
    raw: string;
    numericTr: number;
    numericEn: number;
    tokenStyle:
        "integer" | "tr_decimal" | "tr_grouped" | "en_decimal" | "en_grouped";
    ambiguousDot: boolean;
    ambiguousComma: boolean;
    unitSuffix: "mwh" | "kwh" | null;
};

type ParsedCell =
    | { kind: "blank"; raw: string }
    | { kind: "non_numeric"; raw: string }
    | NumericCell;

type ExtractedInput = {
    lines: string[];
    clockHours: (number | null)[];
    multiColumnExtracted: boolean;
    comparedColumn: number | null;
    skippedRightColumns: number;
};

type AnalysisContext = {
    expectedHours: readonly SampleHour[];
    clockHours: readonly (number | null)[];
    localeChoice: PasteLocaleChoice;
    headerRowDetected: string | null;
    multiColumnExtracted: boolean;
    comparedColumn: number | null;
    skippedRightColumns: number;
    rawRowCount: number;
    ambiguousDotHours: number[];
    ambiguousCommaHours: number[];
    needsLocaleConfirmation: boolean;
    ambiguousExample: { clock: string; raw: string; expectedTr: string } | null;
};

const UNIT_SUFFIX_RE = /(mwh|kwh)$/i;
const CLOCK_HOUR_RE = /^(\d{1,2}):00(?:\s*[–-]\s*\d{1,2}:00)?$/;
const INTEGER_RE = /^-?\d+$/;
const TR_GROUPED_RE = /^-?\d{1,3}(?:\.\d{3})+(?:,\d+)?$/;
const EN_GROUPED_RE = /^-?\d{1,3}(?:,\d{3})+(?:\.\d+)?$/;
const SINGLE_COMMA_RE = /^-?\d+,\d+$/;
const SINGLE_DOT_RE = /^-?\d+\.\d+$/;
const AMBIGUOUS_DOT_RE = /^-?[1-9]\d{0,2}\.\d{3}$/;
const AMBIGUOUS_COMMA_RE = /^-?[1-9]\d{0,2},\d{3}$/;
const HAS_LETTER_RE = /\p{L}/u;

function parseCellToken(rawCell: string): ParsedCell {
    const trimmed = rawCell.trim();
    if (!trimmed) return { kind: "blank", raw: "" };

    let unitSuffix: "mwh" | "kwh" | null = null;
    let body = trimmed.replaceAll("\u2212", "-").replaceAll("\u2013", "-");
    const unitMatch = UNIT_SUFFIX_RE.exec(body);
    if (unitMatch) {
        unitSuffix = unitMatch[1]!.toLowerCase() as "mwh" | "kwh";
        body = body.slice(0, unitMatch.index).trim();
    }
    if (!body) return { kind: "non_numeric", raw: trimmed };

    if (INTEGER_RE.test(body)) {
        const value = Number(body);
        return Number.isFinite(value)
            ? {
                  kind: "number",
                  raw: trimmed,
                  numericTr: value,
                  numericEn: value,
                  tokenStyle: "integer",
                  ambiguousDot: false,
                  ambiguousComma: false,
                  unitSuffix,
              }
            : { kind: "non_numeric", raw: trimmed };
    }

    if (SINGLE_COMMA_RE.test(body)) {
        const ambiguousComma = AMBIGUOUS_COMMA_RE.test(body);
        const asDecimal = Number(body.replace(",", "."));
        const asThousands = ambiguousComma
            ? Number(body.replace(",", ""))
            : asDecimal;
        return Number.isFinite(asDecimal)
            ? {
                  kind: "number",
                  raw: trimmed,
                  numericTr: asDecimal,
                  numericEn: asThousands,
                  tokenStyle: "tr_decimal",
                  ambiguousDot: false,
                  ambiguousComma,
                  unitSuffix,
              }
            : { kind: "non_numeric", raw: trimmed };
    }

    if (SINGLE_DOT_RE.test(body)) {
        const ambiguousDot = AMBIGUOUS_DOT_RE.test(body);
        const asDecimal = Number(body);
        const asThousands = ambiguousDot
            ? Number(body.replace(".", ""))
            : asDecimal;
        return Number.isFinite(asDecimal)
            ? {
                  kind: "number",
                  raw: trimmed,
                  numericTr: asThousands,
                  numericEn: asDecimal,
                  tokenStyle: "en_decimal",
                  ambiguousDot,
                  ambiguousComma: false,
                  unitSuffix,
              }
            : { kind: "non_numeric", raw: trimmed };
    }

    if (TR_GROUPED_RE.test(body)) {
        const value = Number(body.replaceAll(".", "").replace(",", "."));
        return Number.isFinite(value)
            ? {
                  kind: "number",
                  raw: trimmed,
                  numericTr: value,
                  numericEn: value,
                  tokenStyle: "tr_grouped",
                  ambiguousDot: false,
                  ambiguousComma: false,
                  unitSuffix,
              }
            : { kind: "non_numeric", raw: trimmed };
    }

    if (EN_GROUPED_RE.test(body)) {
        const value = Number(body.replaceAll(",", ""));
        return Number.isFinite(value)
            ? {
                  kind: "number",
                  raw: trimmed,
                  numericTr: value,
                  numericEn: value,
                  tokenStyle: "en_grouped",
                  ambiguousDot: false,
                  ambiguousComma: false,
                  unitSuffix,
              }
            : { kind: "non_numeric", raw: trimmed };
    }

    return { kind: "non_numeric", raw: trimmed };
}

function parseClockHour(cell: string): number | null {
    const match = CLOCK_HOUR_RE.exec(cell.trim());
    if (!match) return null;
    const hour = Number(match[1]);
    return hour >= 0 && hour <= 23 ? hour : null;
}

function isHeaderLine(line: string): boolean {
    const trimmed = line.trim();
    if (!trimmed) return false;
    const parsed = parseCellToken(trimmed);
    if (parsed.kind === "number") return false;
    return HAS_LETTER_RE.test(trimmed);
}

function selectTsvValueColumn(rows: readonly (readonly string[])[]): {
    valueCol: number;
    skippedRightColumns: number;
} {
    const maxCols = Math.max(...rows.map((cells) => cells.length));
    let valueCol = Math.max(0, maxCols - 1);
    for (let col = maxCols - 1; col >= 0; col--) {
        const hasValue = rows.some((cells) => {
            const cell = cells[col]?.trim() ?? "";
            return cell.length > 0 && parseCellToken(cell).kind === "number";
        });
        if (hasValue) {
            valueCol = col;
            break;
        }
    }
    let skippedRightColumns = 0;
    for (let col = valueCol + 1; col < maxCols; col++) {
        if (rows.some((cells) => (cells[col]?.trim() ?? "").length > 0)) {
            skippedRightColumns += 1;
        }
    }
    return { valueCol, skippedRightColumns };
}

function extractLines(rawText: string): ExtractedInput {
    const normalized = rawText.replaceAll("\r\n", "\n").replaceAll("\r", "\n");
    const rawLines = normalized.split("\n");
    while (
        rawLines.length > 0 &&
        rawLines[rawLines.length - 1]!.trim() === ""
    ) {
        rawLines.pop();
    }
    if (rawLines.length === 0) {
        return {
            lines: [],
            clockHours: [],
            multiColumnExtracted: false,
            comparedColumn: null,
            skippedRightColumns: 0,
        };
    }
    if (!rawLines.some((line) => line.includes("\t"))) {
        return {
            lines: rawLines,
            clockHours: rawLines.map(() => null),
            multiColumnExtracted: false,
            comparedColumn: null,
            skippedRightColumns: 0,
        };
    }

    const splitRows = rawLines.map((line) =>
        line.split("\t").map((cell) => cell.trim()),
    );
    const { valueCol, skippedRightColumns } = selectTsvValueColumn(splitRows);
    const lines = splitRows.map((cells) => cells[valueCol] ?? "");
    const clockHours = splitRows.map((cells) =>
        valueCol > 0 ? parseClockHour(cells[0] ?? "") : null,
    );
    return {
        lines,
        clockHours,
        multiColumnExtracted: true,
        comparedColumn: valueCol + 1,
        skippedRightColumns,
    };
}

function numericValueFor(
    cell: NumericCell,
    localeChoice: PasteLocaleChoice,
): number {
    if (localeChoice === "tr") return cell.numericTr;
    if (localeChoice === "en") return cell.numericEn;
    if (cell.tokenStyle === "en_decimal") return cell.numericEn;
    return cell.numericTr;
}

function isDotStyle(cell: NumericCell): boolean {
    return cell.tokenStyle === "en_decimal" || cell.tokenStyle === "en_grouped";
}

function matchesDaylightSlice(
    lines: readonly string[],
    expectedHours: readonly SampleHour[],
): boolean {
    const sunlit = expectedHours.filter((hour) => hour.sunlit);
    if (lines.length !== sunlit.length) return false;
    for (let i = 0; i < sunlit.length; i++) {
        const cell = parseCellToken(lines[i]!);
        if (cell.kind !== "number" || cell.unitSuffix === "kwh") return false;
        const val = numericValueFor(cell, "auto");
        if (Math.abs(val - (sunlit[i]!.energyMwh ?? 0)) > 0.051) return false;
    }
    return true;
}

function formatSignedDeltaTr(delta: number, decimals = 2): string {
    const abs = formatMwhTr(Math.abs(delta), decimals);
    if (Math.abs(delta) < 0.0005) return formatMwhTr(0, decimals);
    return delta > 0 ? `+${abs}` : `−${abs}`;
}

function makeResult(
    ctx: AnalysisContext,
    fields: Pick<
        ValidationResult,
        "status" | "primaryIssue" | "matchedCount" | "headline" | "detail"
    > & {
        diffs?: RowDiff[];
        shiftDirection?: -1 | 1 | null;
        roundingStep?: 0.1 | 0.01 | null;
        needsLocaleConfirmation?: boolean;
        ambiguousExample?: AnalysisContext["ambiguousExample"];
    },
): ValidationResult {
    return {
        status: fields.status,
        primaryIssue: fields.primaryIssue,
        matchedCount: fields.matchedCount,
        totalExpected: ctx.expectedHours.length,
        rowCount: ctx.rawRowCount,
        headline: fields.headline,
        detail: fields.detail,
        headerRowDetected: ctx.headerRowDetected,
        multiColumnExtracted: ctx.multiColumnExtracted,
        comparedColumn: ctx.comparedColumn,
        skippedRightColumns: ctx.skippedRightColumns,
        needsLocaleConfirmation:
            fields.needsLocaleConfirmation ?? ctx.needsLocaleConfirmation,
        ambiguousExample:
            fields.ambiguousExample !== undefined
                ? fields.ambiguousExample
                : ctx.ambiguousExample,
        shiftDirection: fields.shiftDirection ?? null,
        roundingStep: fields.roundingStep ?? null,
        diffs: fields.diffs ?? [],
    };
}

function buildAnalysisContext(
    parsed: readonly ParsedCell[],
    expectedHours: readonly SampleHour[],
    clockHours: readonly (number | null)[],
    localeChoice: PasteLocaleChoice,
    headerRowDetected: string | null,
    multiColumnExtracted: boolean,
    comparedColumn: number | null,
    skippedRightColumns: number,
    rawRowCount: number,
): AnalysisContext {
    const ambiguousDotHours: number[] = [];
    const ambiguousCommaHours: number[] = [];
    let hasUnambiguousTrDecimal = false;

    for (let h = 0; h < expectedHours.length; h++) {
        const cell = parsed[h]!;
        if (cell.kind !== "number") continue;
        if (cell.ambiguousDot) ambiguousDotHours.push(h);
        if (cell.ambiguousComma) ambiguousCommaHours.push(h);
        if (
            (cell.tokenStyle === "tr_decimal" && !cell.ambiguousComma) ||
            cell.tokenStyle === "tr_grouped"
        ) {
            hasUnambiguousTrDecimal = true;
        }
    }

    const needsLocaleConfirmation =
        localeChoice === "auto" &&
        (ambiguousDotHours.length > 0 ||
            (ambiguousCommaHours.length > 0 && !hasUnambiguousTrDecimal));
    const firstHour = ambiguousDotHours[0] ?? ambiguousCommaHours[0] ?? null;
    const ambiguousExample =
        firstHour !== null
            ? {
                  clock: expectedHours[firstHour]!.clock,
                  raw: parsed[firstHour]!.raw,
                  expectedTr: expectedHours[firstHour]!.formattedTr,
              }
            : null;

    return {
        expectedHours,
        clockHours,
        localeChoice,
        headerRowDetected,
        multiColumnExtracted,
        comparedColumn,
        skippedRightColumns,
        rawRowCount,
        ambiguousDotHours,
        ambiguousCommaHours,
        needsLocaleConfirmation,
        ambiguousExample,
    };
}

function checkInvalidCells(
    parsed: readonly ParsedCell[],
    ctx: AnalysisContext,
): ValidationResult | null {
    const invalidRows = parsed
        .map((cell, hour) => ({ hour, cell }))
        .filter(({ cell }) => cell.kind !== "number");
    if (invalidRows.length === 0) return null;

    const first = invalidRows[0]!;
    const exp = ctx.expectedHours[first.hour]!;
    const diffs: RowDiff[] = invalidRows.map(({ hour, cell }) => ({
        hour,
        clock: ctx.expectedHours[hour]!.clock,
        expectedTr: ctx.expectedHours[hour]!.formattedTr,
        pastedRaw: cell.raw || "(boş)",
        status: "mismatch",
        note: cell.kind === "blank" ? "Boş hücre" : "Sayısal değil",
    }));
    const validMatchCount = parsed.filter((cell, idx) => {
        if (
            cell.kind !== "number" ||
            isDotStyle(cell) ||
            cell.unitSuffix === "kwh"
        ) {
            return false;
        }
        const val = numericValueFor(cell, ctx.localeChoice);
        return isExactMwh(val, ctx.expectedHours[idx]!.energyMwh ?? 0);
    }).length;
    const label =
        first.cell.kind === "blank"
            ? "boş hücre"
            : `sayısal olmayan değer («${first.cell.raw}»)`;

    return makeResult(ctx, {
        status: "mismatch",
        primaryIssue: "invalid_cell",
        matchedCount: validMatchCount,
        headline: `Sayısal olmayan veya boş hücre (${invalidRows.length} satır)`,
        detail: `${exp.clock} satırında ${label} var (beklenen ${exp.formattedTr} MWh). Formül hatası veya eksik satır olmadığını kontrol edin.`,
        diffs,
    });
}

function checkNegativeValues(
    numericCells: readonly NumericCell[],
    values: readonly number[],
    ctx: AnalysisContext,
): ValidationResult | null {
    const negativeHours = values
        .map((value, hour) => ({ value, hour }))
        .filter(({ value }) => value < 0);
    if (negativeHours.length === 0) return null;

    const first = negativeHours[0]!;
    const exp = ctx.expectedHours[first.hour]!;
    const diffs: RowDiff[] = negativeHours.map(({ hour }) => ({
        hour,
        clock: ctx.expectedHours[hour]!.clock,
        expectedTr: ctx.expectedHours[hour]!.formattedTr,
        pastedRaw: numericCells[hour]!.raw,
        status: "mismatch",
        note: "Negatif üretim",
    }));
    return makeResult(ctx, {
        status: "mismatch",
        primaryIssue: "negative_value",
        matchedCount: ctx.expectedHours.length - negativeHours.length,
        headline: "Negatif üretim değeri tespit edildi",
        detail: `${exp.clock} satırında negatif değer (${numericCells[first.hour]!.raw} MWh) var; beklenen ${exp.formattedTr} MWh. Güneş üretimi negatif olamaz, şablondaki işaret formülünü kontrol edin.`,
        diffs,
    });
}

function checkKwhUnitSuffix(
    numericCells: readonly NumericCell[],
    values: readonly number[],
    ctx: AnalysisContext,
): ValidationResult | null {
    const kwhHours = ctx.expectedHours.filter(
        (item) => numericCells[item.hour]!.unitSuffix === "kwh",
    );
    if (kwhHours.length === 0) return null;

    const focus = kwhHours[0]!;
    const focusCell = numericCells[focus.hour]!;
    const focusMwh = values[focus.hour]! / 1000;
    const diffs: RowDiff[] = kwhHours.map((item) => ({
        hour: item.hour,
        clock: item.clock,
        expectedTr: item.formattedTr,
        pastedRaw: numericCells[item.hour]!.raw,
        status: "mismatch",
        note: "kWh birimi (MWh bekleniyor)",
    }));
    const matchedCount = ctx.expectedHours.filter((item) => {
        const cell = numericCells[item.hour]!;
        return (
            cell.unitSuffix !== "kwh" &&
            !isDotStyle(cell) &&
            isExactMwh(values[item.hour]!, item.energyMwh ?? 0)
        );
    }).length;

    return makeResult(ctx, {
        status: "mismatch",
        primaryIssue: "scaling_1000x",
        matchedCount,
        headline: "kWh birim uyumsuzluğu tespit edildi (MWh bekleniyor)",
        detail: `${focus.clock} satırında «${focusCell.raw}» (${formatMwhTr(focusMwh, 3)} MWh) yapıştırılmış; beklenen ${focus.formattedTr} MWh. Şablon birimini MWh olarak doğrulayın.`,
        diffs,
    });
}

function checkClockLabels(
    numericCells: readonly NumericCell[],
    ctx: AnalysisContext,
): ValidationResult | null {
    const labeled = ctx.clockHours
        .map((parsedHour, rowIdx) => ({ parsedHour, rowIdx }))
        .filter(
            (item): item is { parsedHour: number; rowIdx: number } =>
                item.parsedHour !== null,
        );
    if (labeled.length < 12) return null;

    const mismatched = labeled.filter(
        ({ parsedHour, rowIdx }) => parsedHour !== rowIdx,
    );
    if (mismatched.length === 0) return null;

    const downShiftCount = labeled.filter(
        ({ parsedHour, rowIdx }) => parsedHour === (rowIdx + 23) % 24,
    ).length;
    const upShiftCount = labeled.filter(
        ({ parsedHour, rowIdx }) => parsedHour === (rowIdx + 1) % 24,
    ).length;
    const shiftDirection: -1 | 1 | null =
        downShiftCount >= 12 ? 1 : upShiftCount >= 12 ? -1 : null;

    const first = mismatched[0]!;
    const expectedClock = ctx.expectedHours[first.rowIdx]!.clock;
    const pastedClock = padHour(first.parsedHour);
    const diffs: RowDiff[] = mismatched.map(({ parsedHour, rowIdx }) => ({
        hour: rowIdx,
        clock: ctx.expectedHours[rowIdx]!.clock,
        expectedTr: ctx.expectedHours[rowIdx]!.formattedTr,
        pastedRaw: `${padHour(parsedHour)} · ${numericCells[rowIdx]!.raw}`,
        status: "mismatch",
        note: `Saat etiketi ${padHour(parsedHour)} (beklenen ${ctx.expectedHours[rowIdx]!.clock})`,
    }));

    return makeResult(ctx, {
        status: "mismatch",
        primaryIssue: shiftDirection !== null ? "row_shift" : "value_mismatch",
        matchedCount: ctx.expectedHours.length - mismatched.length,
        headline:
            shiftDirection !== null
                ? "Saat etiketlerinde 1 saat kayma tespit edildi"
                : "Saat etiketleri satır sırasıyla eşleşmiyor",
        detail: `${expectedClock} satırında ${pastedClock} saat etiketi görünüyor. 00:00–23:00 saat sırasının kaymadığından emin olun.`,
        shiftDirection,
        diffs,
    });
}

function checkRowShift(
    numericCells: readonly NumericCell[],
    values: readonly number[],
    ctx: AnalysisContext,
): ValidationResult | null {
    const sunlitHours = ctx.expectedHours.filter((hour) => hour.sunlit);
    const total = ctx.expectedHours.length;
    const shiftedMatchesFor = (shift: -1 | 0 | 1): SampleHour[] =>
        sunlitHours.filter((item) => {
            const idx = item.hour + shift;
            return (
                idx >= 0 &&
                idx < total &&
                isExactMwh(values[idx]!, item.energyMwh ?? 0)
            );
        });

    const zeroMatches = shiftedMatchesFor(0);
    const downMatches = shiftedMatchesFor(1);
    const upMatches = shiftedMatchesFor(-1);
    if (
        !(
            downMatches.length >= 10 && downMatches.length > zeroMatches.length
        ) &&
        !(upMatches.length >= 10 && upMatches.length > zeroMatches.length)
    ) {
        return null;
    }

    const direction: -1 | 1 = downMatches.length >= upMatches.length ? 1 : -1;
    const matchedList = direction === 1 ? downMatches : upMatches;
    const exampleSource =
        matchedList.find((item) => item.hour === 8) ?? matchedList[0]!;
    const exampleTarget = ctx.expectedHours[exampleSource.hour + direction]!;

    const diffs: RowDiff[] = [];
    let matchedCount = 0;
    for (let h = 0; h < total; h++) {
        const exp = ctx.expectedHours[h]!;
        if (isExactMwh(values[h]!, exp.energyMwh ?? 0)) {
            matchedCount += 1;
        } else {
            diffs.push({
                hour: h,
                clock: exp.clock,
                expectedTr: exp.formattedTr,
                pastedRaw: numericCells[h]!.raw,
                status: "mismatch",
                note:
                    direction === 1
                        ? "1 satır aşağı kaymış"
                        : "1 satır yukarı kaymış",
            });
        }
    }
    const detail =
        direction === 1
            ? `${exampleSource.clock} değeri (${exampleSource.formattedTr} MWh) ${exampleTarget.clock} satırında görünüyor. İlk satırın 00:00 olduğundan ve başlık satırının veri alanına kaymadığından emin olun.`
            : `${exampleSource.clock} değeri (${exampleSource.formattedTr} MWh) ${exampleTarget.clock} satırında görünüyor. 00:00 satırının atlanmadığından emin olun.`;

    return makeResult(ctx, {
        status: "mismatch",
        primaryIssue: "row_shift",
        matchedCount,
        headline:
            direction === 1
                ? "1 satır aşağı kayma tespit edildi"
                : "1 satır yukarı kayma tespit edildi",
        detail,
        shiftDirection: direction,
        diffs,
    });
}

function checkScalingError(
    numericCells: readonly NumericCell[],
    values: readonly number[],
    ctx: AnalysisContext,
): ValidationResult | null {
    const sunlitHours = ctx.expectedHours.filter((hour) => hour.sunlit);
    const scaledUp = sunlitHours.filter((item) => {
        const expected = item.energyMwh ?? 0;
        return (
            expected > 0 && Math.abs(values[item.hour]! - expected * 1000) <= 1
        );
    });
    const scaledDown = sunlitHours.filter((item) => {
        const expected = item.energyMwh ?? 0;
        return (
            expected > 0 &&
            Math.abs(values[item.hour]! - expected / 1000) <= 0.00001
        );
    });
    const localeThousandsUp =
        (ctx.localeChoice === "tr" &&
            ctx.ambiguousDotHours.some(
                (h) =>
                    Math.abs(
                        values[h]! -
                            (ctx.expectedHours[h]!.energyMwh ?? 0) * 1000,
                    ) <= 1,
            )) ||
        (ctx.localeChoice === "en" &&
            ctx.ambiguousCommaHours.some(
                (h) =>
                    Math.abs(
                        values[h]! -
                            (ctx.expectedHours[h]!.energyMwh ?? 0) * 1000,
                    ) <= 1,
            ));

    if (scaledUp.length < 10 && scaledDown.length < 10 && !localeThousandsUp) {
        return null;
    }

    const isUp = scaledUp.length >= scaledDown.length;
    const candidates = isUp ? scaledUp : scaledDown;
    const focusHour =
        candidates.find((item) => item.hour === 10) ??
        candidates[0] ??
        ctx.expectedHours[10]!;

    const diffs: RowDiff[] = [];
    let matchedCount = 0;
    for (let h = 0; h < ctx.expectedHours.length; h++) {
        const exp = ctx.expectedHours[h]!;
        const target = exp.energyMwh ?? 0;
        if (isExactMwh(values[h]!, target) && !isDotStyle(numericCells[h]!)) {
            matchedCount += 1;
        } else {
            const ratioMatch = isUp
                ? Math.abs(values[h]! - target * 1000) <= 1
                : Math.abs(values[h]! - target / 1000) <= 0.00001;
            diffs.push({
                hour: h,
                clock: exp.clock,
                expectedTr: exp.formattedTr,
                pastedRaw: numericCells[h]!.raw,
                status: "mismatch",
                note: ratioMatch
                    ? isUp
                        ? "1.000× büyük (kWh / binlik)"
                        : "1.000× küçük"
                    : "Değer farklı",
            });
        }
    }

    const detail = isUp
        ? `${focusHour.clock} satırında beklenen ${focusHour.formattedTr} MWh, yapıştırılan ${numericCells[focusHour.hour]!.raw} (1.000 katı). Şablon birimini (MWh/kWh) ve ondalık/binlik ayıracını kontrol edin.`
        : `${focusHour.clock} satırında beklenen ${focusHour.formattedTr} MWh, yapıştırılan ${numericCells[focusHour.hour]!.raw} (binde biri). Şablon birimini (MWh/kWh) kontrol edin.`;

    return makeResult(ctx, {
        status: "mismatch",
        primaryIssue: "scaling_1000x",
        matchedCount,
        headline: "1.000× birim veya binlik ölçek hatası",
        detail,
        diffs,
    });
}

function checkDecimalOrExact(
    numericCells: readonly NumericCell[],
    values: readonly number[],
    ctx: AnalysisContext,
): ValidationResult | null {
    const allNumericallyExact = ctx.expectedHours.every((item) =>
        isExactMwh(values[item.hour]!, item.energyMwh ?? 0),
    );
    if (!allNumericallyExact) return null;

    const dotHours = ctx.expectedHours.filter((item) =>
        isDotStyle(numericCells[item.hour]!),
    );
    if (dotHours.length > 0) {
        const focusHour =
            dotHours.find((item) => item.hour === 10) ??
            dotHours.find((item) => item.hour === 7) ??
            dotHours.find((item) => item.sunlit) ??
            dotHours[0]!;
        const matchedCount = ctx.expectedHours.length - dotHours.length;
        const diffs: RowDiff[] = dotHours.map((item) => ({
            hour: item.hour,
            clock: item.clock,
            expectedTr: item.formattedTr,
            pastedRaw: numericCells[item.hour]!.raw,
            status: "separator",
            note: "Nokta (.) yerine virgül (,) bekleniyor",
        }));
        const baseSentence =
            matchedCount > 0
                ? `24 saatin ${formatCountAccusativeTr(matchedCount)} eşleşti. ${focusHour.clock} satırında beklenen ${focusHour.formattedTr} MWh, yapıştırılan ${numericCells[focusHour.hour]!.raw} MWh — Excel ondalık/binlik ayıracını kontrol edin.`
                : `24 saatte nokta (.) ondalık ayıracı kullanılmış: ${focusHour.clock} satırında beklenen ${focusHour.formattedTr} MWh, yapıştırılan ${numericCells[focusHour.hour]!.raw} MWh — Excel ondalık/binlik ayıracını kontrol edin.`;
        const localeSuffix =
            ctx.localeChoice === "en"
                ? " İngilizce Excel seçimiyle sayısal değerler eşleşiyor; Türkçe şablonlara yapıştırırken nokta binlik ayıracı olarak okunabilir."
                : "";

        return makeResult(ctx, {
            status: ctx.needsLocaleConfirmation ? "ambiguous" : "mismatch",
            primaryIssue: "decimal_separator",
            matchedCount,
            headline:
                ctx.localeChoice === "en"
                    ? "İngilizce ondalık nokta (.) biçimi — Türkçe şablonda dikkat"
                    : "Ondalık/binlik ayıracı uyumsuzluğu",
            detail: baseSentence + localeSuffix,
            diffs,
        });
    }

    if (ctx.needsLocaleConfirmation && ctx.ambiguousExample) {
        return makeResult(ctx, {
            status: "ambiguous",
            primaryIssue: "ambiguous_locale",
            matchedCount: ctx.expectedHours.length,
            headline: "Yerel ayar onayı gerekli",
            detail: `${ctx.ambiguousExample.clock} satırındaki ${ctx.ambiguousExample.raw} değeri İngilizce Excel'de binlik ayıracı olarak okunabilir. Kullandığınız Excel yerel ayarını aşağıdan onaylayın.`,
            needsLocaleConfirmation: true,
        });
    }

    const comparedCol = ctx.comparedColumn ?? 1;
    return makeResult(ctx, {
        status: ctx.headerRowDetected ? "mismatch" : "exact",
        primaryIssue: ctx.headerRowDetected ? "header_row" : "exact",
        matchedCount: ctx.expectedHours.length,
        headline: ctx.headerRowDetected
            ? "Başlık satırı veri alanına yapıştırılmış"
            : ctx.multiColumnExtracted
              ? ctx.skippedRightColumns > 0
                  ? `${comparedCol}. sütun örnek tahmin sütunuyla 24/24 eşleşti (sağdaki ${ctx.skippedRightColumns} sayısal olmayan sütun atlandı)`
                  : `${comparedCol}. sütun örnek tahmin sütunuyla 24/24 eşleşti`
              : "Örnek tahmin sütunu 24/24 bire bir eşleşti",
        detail: ctx.headerRowDetected
            ? `Başlık satırı («${ctx.headerRowDetected}») çıkarıldığında 24 saatin 24'ü eşleşiyor (toplam ${SAMPLE_PLANT.dailyTotalLabelTr} MWh). Şablonunuza yalnız 24 sayısal satır yapıştırın.`
            : ctx.multiColumnExtracted
              ? ctx.skippedRightColumns > 0
                  ? `Çok sütunlu yapıştırmada yalnız ${comparedCol}. sütun kontrol edildi (günlük toplam ${SAMPLE_PLANT.dailyTotalLabelTr} MWh); sağındaki ${ctx.skippedRightColumns} dolu ancak sayısal olmayan sütun karşılaştırılmadı. Hatalı veya boş olmayan sütunları kontrol edin.`
                  : `Çok sütunlu yapıştırmada yalnız ${comparedCol}. sütun kontrol edildi; 24 saatlik değer Pyracast örnek tahmin sütunuyla bire bir eşleşti (günlük toplam ${SAMPLE_PLANT.dailyTotalLabelTr} MWh). Diğer sütunlar karşılaştırılmadı.`
              : `Yapıştırılan 24 saatlik değer Pyracast örnek tahmin sütunuyla bire bir eşleşti (günlük toplam ${SAMPLE_PLANT.dailyTotalLabelTr} MWh).`,
        needsLocaleConfirmation: false,
        ambiguousExample: null,
    });
}

function checkRoundingDrift(
    numericCells: readonly NumericCell[],
    values: readonly number[],
    ctx: AnalysisContext,
): ValidationResult | null {
    const matchesRounding = (decimals: 1 | 2): boolean =>
        ctx.expectedHours.every((item) =>
            isExactMwh(
                values[item.hour]!,
                roundedEnergy(item.energyMwh ?? 0, 1, decimals),
            ),
        );

    const decimals: 1 | 2 | null = matchesRounding(1)
        ? 1
        : matchesRounding(2)
          ? 2
          : null;
    if (decimals === null) return null;

    const roundingStep: 0.1 | 0.01 = decimals === 1 ? 0.1 : 0.01;
    const pastedSum = values.reduce((sum, v) => sum + v, 0);
    const expectedSum = ctx.expectedHours.reduce(
        (sum, h) => sum + (h.energyMwh ?? 0),
        0,
    );
    const diffs: RowDiff[] = [];
    let exactCount = 0;
    for (let h = 0; h < ctx.expectedHours.length; h++) {
        const exp = ctx.expectedHours[h]!;
        if (isExactMwh(values[h]!, exp.energyMwh ?? 0)) {
            exactCount += 1;
        } else {
            diffs.push({
                hour: h,
                clock: exp.clock,
                expectedTr: exp.formattedTr,
                pastedRaw: numericCells[h]!.raw,
                status: "rounding",
                note: `${decimals === 1 ? "0,1" : "0,01"} MWh yuvarlama`,
            });
        }
    }
    const focus = ctx.expectedHours[10]!;
    const stepLabel = decimals === 1 ? "0,1 MWh GÖP" : "0,01 MWh";
    return makeResult(ctx, {
        status: "rounding",
        primaryIssue: "rounding_drift",
        matchedCount: exactCount,
        headline: `Yuvarlama farkı (${stepLabel} adımı)`,
        detail: `24 saatin tümü ${stepLabel} yuvarlanmış değerlerle eşleşiyor (ör. ${focus.clock} satırında beklenen ${focus.formattedTr} MWh, yapıştırılan ${numericCells[focus.hour]!.raw} MWh; günlük toplam farkı ${formatSignedDeltaTr(pastedSum - expectedSum, 2)} MWh). Şablonunuz teklif adımına yuvarlıyorsa normaldir; tam 3 ondalık gerekiyorsa hücre biçimini kontrol edin.`,
        roundingStep,
        diffs,
    });
}

function buildValueMismatch(
    numericCells: readonly NumericCell[],
    values: readonly number[],
    ctx: AnalysisContext,
): ValidationResult {
    const diffs: RowDiff[] = [];
    let matchedCount = 0;
    for (let h = 0; h < ctx.expectedHours.length; h++) {
        const exp = ctx.expectedHours[h]!;
        const target = exp.energyMwh ?? 0;
        const close = isExactMwh(values[h]!, target);
        const dot = isDotStyle(numericCells[h]!);
        if (close && !dot) {
            matchedCount += 1;
        } else {
            diffs.push({
                hour: h,
                clock: exp.clock,
                expectedTr: exp.formattedTr,
                pastedRaw: numericCells[h]!.raw,
                status: close && dot ? "separator" : "mismatch",
                note:
                    close && dot
                        ? "Nokta (.) ayıracı"
                        : `Fark: ${formatSignedDeltaTr(values[h]! - target, 3)} MWh`,
            });
        }
    }
    const firstDiff = diffs[0]!;
    return makeResult(ctx, {
        status: "mismatch",
        primaryIssue: "value_mismatch",
        matchedCount,
        headline: `24 saatin ${formatCountAccusativeTr(matchedCount)} eşleşti (${diffs.length} saat farklı)`,
        detail: `${firstDiff.clock} satırında beklenen ${firstDiff.expectedTr} MWh, yapıştırılan ${firstDiff.pastedRaw} MWh.`,
        diffs,
    });
}

function validateTwentyFourRows(
    lines: readonly string[],
    clockHours: readonly (number | null)[],
    localeChoice: PasteLocaleChoice,
    expectedHours: readonly SampleHour[],
    headerRowDetected: string | null,
    multiColumnExtracted: boolean,
    comparedColumn: number | null,
    skippedRightColumns: number,
    rawRowCount: number,
): ValidationResult {
    const parsed = lines.map(parseCellToken);
    const ctx = buildAnalysisContext(
        parsed,
        expectedHours,
        clockHours,
        localeChoice,
        headerRowDetected,
        multiColumnExtracted,
        comparedColumn,
        skippedRightColumns,
        rawRowCount,
    );

    const invalidResult = checkInvalidCells(parsed, ctx);
    if (invalidResult) return invalidResult;

    const numericCells = parsed as NumericCell[];
    const values = numericCells.map((cell) =>
        numericValueFor(cell, localeChoice),
    );

    return (
        checkNegativeValues(numericCells, values, ctx) ??
        checkKwhUnitSuffix(numericCells, values, ctx) ??
        checkClockLabels(numericCells, ctx) ??
        checkRowShift(numericCells, values, ctx) ??
        checkScalingError(numericCells, values, ctx) ??
        checkDecimalOrExact(numericCells, values, ctx) ??
        checkRoundingDrift(numericCells, values, ctx) ??
        buildValueMismatch(numericCells, values, ctx)
    );
}

export function validatePastedColumn(
    rawText: string,
    localeChoice: PasteLocaleChoice = "auto",
    expectedHours: readonly SampleHour[] = SAMPLE_HOURS,
): ValidationResult {
    const {
        lines,
        clockHours,
        multiColumnExtracted,
        comparedColumn,
        skippedRightColumns,
    } = extractLines(rawText);
    const totalExpected = expectedHours.length;

    if (lines.length === 0) {
        return {
            status: "empty",
            primaryIssue: "empty",
            matchedCount: 0,
            totalExpected,
            rowCount: 0,
            headline: "Karşılaştırma için 24 satır yapıştırın",
            detail: "Sütunu kopyalayıp kendi Excel sayfanızdan geçirdikten sonra buraya geri yapıştırın. Veriniz tarayıcıdan dışarı çıkmaz.",
            headerRowDetected: null,
            multiColumnExtracted: false,
            comparedColumn: null,
            skippedRightColumns: 0,
            needsLocaleConfirmation: false,
            ambiguousExample: null,
            shiftDirection: null,
            roundingStep: null,
            diffs: [],
        };
    }

    if (lines.length === totalExpected + 1 && isHeaderLine(lines[0]!)) {
        const headerText = lines[0]!.trim();
        const inner = validateTwentyFourRows(
            lines.slice(1),
            clockHours.slice(1),
            localeChoice,
            expectedHours,
            headerText,
            multiColumnExtracted,
            comparedColumn,
            skippedRightColumns,
            lines.length,
        );
        if (inner.primaryIssue === "header_row") return inner;
        return {
            ...inner,
            status: "mismatch",
            headerRowDetected: headerText,
            headline: `Başlık satırı («${headerText}») ve ${inner.headline.toLocaleLowerCase("tr")}`,
            detail: `Başlık satırı veri alanına yapıştırılmış (25 satır). ${inner.detail}`,
        };
    }

    const maybeHeader =
        lines.length === 15 && isHeaderLine(lines[0]!)
            ? lines[0]!.trim()
            : null;
    const candidateDaylight = maybeHeader ? lines.slice(1) : lines;
    if (matchesDaylightSlice(candidateDaylight, expectedHours)) {
        return {
            status: "mismatch",
            primaryIssue: "row_count",
            matchedCount: 0,
            totalExpected,
            rowCount: lines.length,
            headline: `${lines.length} satır yapıştırıldı — 24 satır bekleniyor`,
            detail: "Bu 14 değer örnek Excel dosyasındaki gün ışığı saatleriyle (06:00–19:00) eşleşiyor. 24 saatlik GÖP/KGÜP sütunu için gece saatleri (00:00–05:00 ve 20:00–23:00) 0,000 olarak eklenmeli veya «24 saati kopyala» düğmesi kullanılmalıdır.",
            headerRowDetected: maybeHeader,
            multiColumnExtracted,
            comparedColumn,
            skippedRightColumns,
            needsLocaleConfirmation: false,
            ambiguousExample: null,
            shiftDirection: null,
            roundingStep: null,
            diffs: [],
        };
    }

    if (lines.length !== totalExpected) {
        const delta = lines.length - totalExpected;
        const deltaText =
            delta < 0
                ? `${Math.abs(delta)} satır eksik`
                : `${delta} fazla satır`;
        return {
            status: "mismatch",
            primaryIssue: "row_count",
            matchedCount: 0,
            totalExpected,
            rowCount: lines.length,
            headline: `${lines.length} satır yapıştırıldı — 24 satır bekleniyor (${deltaText})`,
            detail:
                delta < 0
                    ? "00:00–23:00 arası 24 saatin tamamını seçip yapıştırın; gece saatlerinin (0,000) eksilmediğinden emin olun."
                    : "Başlık, toplam satırı veya fazladan boş olmayan satırlar seçilmiş olabilir. Yalnız 00:00–23:00 arası 24 sayısal satırı yapıştırın.",
            headerRowDetected: isHeaderLine(lines[0]!)
                ? lines[0]!.trim()
                : null,
            multiColumnExtracted,
            comparedColumn,
            skippedRightColumns,
            needsLocaleConfirmation: false,
            ambiguousExample: null,
            shiftDirection: null,
            roundingStep: null,
            diffs: [],
        };
    }

    return validateTwentyFourRows(
        lines,
        clockHours,
        localeChoice,
        expectedHours,
        null,
        multiColumnExtracted,
        comparedColumn,
        skippedRightColumns,
        lines.length,
    );
}
