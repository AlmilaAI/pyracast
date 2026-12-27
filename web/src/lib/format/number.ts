export const MISSING = "—";

const UNIT_SPACE = " ";
const MAX_FRACTION_DIGITS = 20;
const ENERGY_ROUNDING_MODE = "halfExpand" as const;

export type SummaryPolicy = {
    scale: UnitScale;
    summary_decimals: number;
};

export type HourlyPolicy = {
    scale: UnitScale;
    hourly_decimals: number;
};

const showsZero = ({ type, value }: Intl.NumberFormatPart) =>
    (type !== "integer" && type !== "fraction") || /^0+$/.test(value);

function decimalText(
    locale: string,
    value: Intl.StringNumericLiteral,
    options: Intl.NumberFormatOptions,
): string {
    const parts = new Intl.NumberFormat(locale, options).formatToParts(value);
    const zero = parts.every(showsZero);
    return parts
        .filter(({ type }) => !zero || type !== "minusSign")
        .map(({ value: text }) => text)
        .join("");
}

function shiftDecimalText(
    value: number,
    places: number,
): Intl.StringNumericLiteral {
    if (value === 0) return "0";
    if (places === 0) return String(value) as Intl.StringNumericLiteral;
    const [mantissa = "0", exponent = "0"] = value.toExponential().split("e");
    return `${mantissa}e${Number(exponent) + places}` as Intl.StringNumericLiteral;
}

function scaleDecimalText(
    value: number,
    scale: UnitScale,
): Intl.StringNumericLiteral {
    return shiftDecimalText(value, scale === 1000 ? 3 : 0);
}

function numberText(
    locale: string,
    value: unknown,
    options: Intl.NumberFormatOptions,
): string {
    if (typeof value !== "number" || !Number.isFinite(value)) return MISSING;
    const parts = new Intl.NumberFormat(locale, options).formatToParts(value);
    const zero = parts.every(showsZero);
    return parts
        .filter(({ type }) => !zero || type !== "minusSign")
        .map(({ value: text }) => text)
        .join("");
}

function decimalsOf(value: number): number {
    const [digits = "", exponent = "0"] = value.toExponential().split("e");
    const fraction = digits.split(".")[1]?.length ?? 0;
    return Math.min(
        Math.max(fraction - Number(exponent), 0),
        MAX_FRACTION_DIGITS,
    );
}

export function formatEditableDecimal(
    locale: string,
    value: number | null | undefined,
): string {
    return value == null
        ? ""
        : new Intl.NumberFormat(locale, {
              useGrouping: false,
              maximumSignificantDigits: 21,
          }).format(value);
}

export function formatMeasuredPower(
    locale: string,
    valueMw: number,
    units: { scale: UnitScale; power: string },
): string {
    const decimals = units.scale === 1000 ? 0 : 1;
    const text = decimalText(locale, scaleDecimalText(valueMw, units.scale), {
        minimumFractionDigits: decimals,
        maximumFractionDigits: decimals,
        roundingMode: ENERGY_ROUNDING_MODE,
    });
    return `${text}${UNIT_SPACE}${units.power}`;
}

export function decimalMark(locale: string): string {
    return new Intl.NumberFormat(locale)
        .formatToParts(1.1)
        .find(({ type }) => type === "decimal")!.value;
}

export function formatStoredCoordinate(
    locale: string,
    value: number | undefined,
): string {
    return value === undefined
        ? ""
        : new Intl.NumberFormat(locale, {
              useGrouping: false,
              minimumFractionDigits: 4,
              maximumFractionDigits: 6,
              signDisplay: "negative",
          }).format(value);
}

export function formatRecorded(locale: string, value: unknown): string {
    const digits =
        typeof value === "number" && Number.isFinite(value)
            ? decimalsOf(value)
            : 0;
    return numberText(locale, value, {
        minimumFractionDigits: digits,
        maximumFractionDigits: digits,
    });
}

export function formatRecordedQuantity(
    locale: string,
    value: unknown,
    unit: string,
): string {
    const number = formatRecorded(locale, value);
    return number === MISSING ? MISSING : `${number}${UNIT_SPACE}${unit}`;
}

export function formatComputed(locale: string, value: unknown): string {
    return numberText(locale, value, { maximumFractionDigits: 3 });
}

export function formatPanelPower(
    locale: string,
    value: number,
    units: SummaryPolicy & { dc_power: string },
): string {
    const number = numberText(locale, scaleDecimal(value, units.scale), {
        maximumFractionDigits: Math.max(2, units.summary_decimals),
    });
    return `${number}${UNIT_SPACE}${units.dc_power}`;
}

/** Panel power for a list of plants, where the size and not the plant's own unit picks kWp or MWp. */
export function formatPlantSize(locale: string, megawatts: number): string {
    const kilowatts = scaleDecimal(megawatts, 1000);
    // From 999.995 on two decimals would write 1,000 kWp.
    const [value, unit] =
        kilowatts < 999.995 ? [kilowatts, "kWp"] : [megawatts, "MWp"];
    return `${numberText(locale, value, { maximumFractionDigits: 2 })}${UNIT_SPACE}${unit}`;
}

export function formatArrayPower(
    locale: string,
    value: unknown,
    units: HourlyPolicy & { dc_power: string },
): string {
    if (typeof value !== "number" || !Number.isFinite(value)) return MISSING;
    const number = numberText(locale, scaleDecimal(value, units.scale), {
        maximumFractionDigits: units.hourly_decimals,
    });
    return `${number}${UNIT_SPACE}${units.dc_power}`;
}

export function formatEditableHourly(
    locale: string,
    value: number,
    units: HourlyPolicy,
): string {
    return decimalText(locale, scaleDecimalText(value, units.scale), {
        useGrouping: false,
        minimumFractionDigits: units.hourly_decimals,
        maximumFractionDigits: units.hourly_decimals,
        roundingMode: ENERGY_ROUNDING_MODE,
    });
}

export function formatEditableStored(
    locale: string,
    value: number,
    scale: UnitScale,
    minDecimals: number,
    maxDecimals: number = storageEnergyDecimals(scale),
): string {
    return decimalText(locale, scaleDecimalText(value, scale), {
        useGrouping: false,
        minimumFractionDigits: minDecimals,
        maximumFractionDigits: Math.max(minDecimals, maxDecimals),
        roundingMode: ENERGY_ROUNDING_MODE,
    });
}

export function formatEnergyUnitEquivalent(
    locale: string,
    value: number,
    fromUnit: "MWh" | "kWh",
    displayUnit: "MWh" | "kWh",
    decimals: number,
): string {
    const otherUnit = displayUnit === "kWh" ? "MWh" : "kWh";
    const otherScale: UnitScale = otherUnit === "kWh" ? 1000 : 1;
    const otherDecimals =
        displayUnit === "kWh" ? decimals + 3 : Math.max(0, decimals - 3);
    const maxDecimals = Math.max(
        otherDecimals,
        storageEnergyDecimals(otherScale),
    );
    const places = fromUnit === otherUnit ? 0 : otherUnit === "kWh" ? 3 : -3;
    const text = decimalText(locale, shiftDecimalText(value, places), {
        minimumFractionDigits: otherDecimals,
        maximumFractionDigits: maxDecimals,
        roundingMode: ENERGY_ROUNDING_MODE,
    });
    return `${text}${UNIT_SPACE}${otherUnit}`;
}

export function formatSummary(
    locale: string,
    value: unknown,
    units: SummaryPolicy,
): string {
    if (typeof value !== "number" || !Number.isFinite(value)) return MISSING;
    return decimalText(locale, scaleDecimalText(value, units.scale), {
        minimumFractionDigits: units.summary_decimals,
        maximumFractionDigits: units.summary_decimals,
        roundingMode: ENERGY_ROUNDING_MODE,
    });
}

export function formatSummaryQuantity(
    locale: string,
    value: unknown,
    units: SummaryPolicy & { energy: string },
): string {
    const number = formatSummary(locale, value, units);
    return number === MISSING
        ? MISSING
        : `${number}${UNIT_SPACE}${units.energy}`;
}

export function formatHourly(
    locale: string,
    value: unknown,
    units: HourlyPolicy,
): string {
    if (typeof value !== "number" || !Number.isFinite(value)) return MISSING;
    return decimalText(locale, scaleDecimalText(value, units.scale), {
        minimumFractionDigits: units.hourly_decimals,
        maximumFractionDigits: units.hourly_decimals,
        roundingMode: ENERGY_ROUNDING_MODE,
    });
}

export function formatHourlyQuantity(
    locale: string,
    value: unknown,
    units: HourlyPolicy & { energy: string },
): string {
    const number = formatHourly(locale, value, units);
    return number === MISSING
        ? MISSING
        : `${number}${UNIT_SPACE}${units.energy}`;
}

export function formatSigned(
    locale: string,
    value: unknown,
    fractionDigits: number,
): string {
    if (typeof value !== "number" || !Number.isFinite(value)) return MISSING;
    return decimalText(locale, shiftDecimalText(value, 0), {
        minimumFractionDigits: fractionDigits,
        maximumFractionDigits: fractionDigits,
        signDisplay: "exceptZero",
        roundingMode: ENERGY_ROUNDING_MODE,
    }).replace("-", "−");
}

export function formatSignedHourly(
    locale: string,
    value: unknown,
    units: HourlyPolicy,
): string {
    if (typeof value !== "number" || !Number.isFinite(value)) return MISSING;
    return decimalText(locale, scaleDecimalText(value, units.scale), {
        minimumFractionDigits: units.hourly_decimals,
        maximumFractionDigits: units.hourly_decimals,
        signDisplay: "exceptZero",
        roundingMode: ENERGY_ROUNDING_MODE,
    }).replace("-", "−");
}

export function formatRecordedScaled(
    locale: string,
    value: unknown,
    scale: UnitScale,
): string {
    if (typeof value !== "number" || !Number.isFinite(value)) return MISSING;
    return formatRecorded(locale, scaleDecimal(value, scale));
}

export function formatRecordedQuantityScaled(
    locale: string,
    value: unknown,
    unit: string,
    scale: UnitScale,
): string {
    const number = formatRecordedScaled(locale, value, scale);
    return number === MISSING ? MISSING : `${number}${UNIT_SPACE}${unit}`;
}

export function formatPercent(
    locale: string,
    fraction: unknown,
    maximumFractionDigits = 0,
    minimumFractionDigits = 0,
): string {
    return numberText(locale, fraction, {
        style: "percent",
        maximumFractionDigits,
        minimumFractionDigits,
    });
}

export function storageEnergyDecimals(scale: UnitScale): number {
    return scale === 1000 ? 3 : 6;
}

export function roundedEnergy(
    value: number,
    scale: UnitScale,
    decimals: number,
): number {
    return Number(
        decimalText("en", scaleDecimalText(value, scale), {
            useGrouping: false,
            maximumFractionDigits: decimals,
            roundingMode: ENERGY_ROUNDING_MODE,
        }),
    );
}

export type UnitScale = 1 | 1000;

export type ExistingPlantUnit =
    | "MWh"
    | "kWh"
    | "MW"
    | "kW"
    | "MWe"
    | "kWe"
    | "MWp"
    | "kWp"
    | "MW AC"
    | "kW AC";

const OTHER_UNIT: Record<
    ExistingPlantUnit,
    { unit: ExistingPlantUnit; direction: "up" | "down" }
> = {
    MWh: { unit: "kWh", direction: "up" },
    kWh: { unit: "MWh", direction: "down" },
    MW: { unit: "kW", direction: "up" },
    kW: { unit: "MW", direction: "down" },
    MWe: { unit: "kWe", direction: "up" },
    kWe: { unit: "MWe", direction: "down" },
    MWp: { unit: "kWp", direction: "up" },
    kWp: { unit: "MWp", direction: "down" },
    "MW AC": { unit: "kW AC", direction: "up" },
    "kW AC": { unit: "MW AC", direction: "down" },
};

function shiftDecimal(value: number, places: number): number {
    if (!Number.isFinite(value) || value === 0 || places === 0) return value;
    const [mantissa = "0", exponent = "0"] = value.toExponential().split("e");
    return Number(`${mantissa}e${Number(exponent) + places}`);
}

export function scaleDecimal(value: number, scale: UnitScale): number {
    return shiftDecimal(value, scale === 1000 ? 3 : 0);
}

export function unscaleDecimal(value: number, scale: UnitScale): number {
    return shiftDecimal(value, scale === 1000 ? -3 : 0);
}

export function otherUnitEquivalent(
    value: number | null | undefined,
    unit: ExistingPlantUnit,
): { value: number; unit: ExistingPlantUnit } | null {
    if (value == null || !Number.isFinite(value) || value <= 0) return null;
    const other = OTHER_UNIT[unit];
    return {
        value:
            other.direction === "up"
                ? scaleDecimal(value, 1000)
                : unscaleDecimal(value, 1000),
        unit: other.unit,
    };
}

const MULTI_DOT_THOUSANDS = /^[1-9]\d*(?:\.\d{3}){2,}$/;
const SINGLE_DOT_THOUSANDS = /^[1-9]\d*\.\d{3}$/;
const MULTI_COMMA_THOUSANDS = /^[1-9]\d*(?:,\d{3}){2,}$/;
const SINGLE_COMMA_THOUSANDS = /^[1-9]\d*,\d{3}$/;

export type ThousandsDotIssue =
    | { kind: "multi_dot"; typed: string; whole: string }
    | { kind: "single_dot"; typed: string; whole: string; decimal: number }
    | { kind: "multi_comma"; typed: string; whole: string }
    | { kind: "single_comma"; typed: string; whole: string; decimal: number };

export function ambiguousThousandsDot(
    text: string,
    scale: UnitScale,
    initialText?: string,
    confirmedDecimal?: string | null,
    locale?: string,
): ThousandsDotIssue | null {
    const trimmed = text.trim();
    if (!trimmed) return null;
    const isEnglish = locale?.toLowerCase().startsWith("en") ?? false;
    if (isEnglish && MULTI_COMMA_THOUSANDS.test(trimmed)) {
        return {
            kind: "multi_comma",
            typed: trimmed,
            whole: trimmed.replaceAll(",", ""),
        };
    }
    if (scale === 1000 && MULTI_DOT_THOUSANDS.test(trimmed)) {
        return {
            kind: "multi_dot",
            typed: trimmed,
            whole: trimmed.replaceAll(".", ""),
        };
    }
    if (initialText !== undefined && trimmed === initialText.trim()) {
        return null;
    }
    if (confirmedDecimal != null && trimmed === confirmedDecimal.trim()) {
        return null;
    }
    if (isEnglish && SINGLE_COMMA_THOUSANDS.test(trimmed)) {
        return {
            kind: "single_comma",
            typed: trimmed,
            whole: trimmed.replaceAll(",", ""),
            decimal: Number(trimmed.replace(",", ".")),
        };
    }
    if (scale === 1000 && SINGLE_DOT_THOUSANDS.test(trimmed)) {
        return {
            kind: "single_dot",
            typed: trimmed,
            whole: trimmed.replaceAll(".", ""),
            decimal: Number(trimmed),
        };
    }
    return null;
}
