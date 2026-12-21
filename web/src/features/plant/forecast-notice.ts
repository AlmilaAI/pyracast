import type { components } from "@/lib/schema";
import { formatDay, formatDayMonth } from "@/lib/format/time";

export type ForecastReason = components["schemas"]["ForecastReasonOutput"];
type Translator = (
    key: string,
    values?: Record<string, string | number>,
) => string;
type Options = {
    surface: "registration" | "pending" | "settings" | "forecast";
    canWrite: boolean;
    locale: string;
    inverterLabel?: string;
    omitDatePrefix?: boolean;
};

function progressText(
    notice: Translator,
    p: NonNullable<ForecastReason["progress"]>,
    { locale }: Options,
) {
    const suffix =
        p.meter_hours < p.required_meter_hours
            ? "meter_hours"
            : p.daylight_hours !== null
              ? "progress"
              : "meter_days";
    return notice(`gathering_history_${suffix}`, {
        days: Math.min(p.meter_days, p.required_meter_days),
        requiredDays: p.required_meter_days,
        meterHours: Math.min(p.meter_hours, p.required_meter_hours),
        requiredMeterHours: p.required_meter_hours,
        daylightHours:
            p.daylight_hours === null
                ? 0
                : Math.min(p.daylight_hours, p.required_daylight_hours),
        requiredDaylightHours: p.required_daylight_hours,
        date: formatDayMonth(locale, p.as_of),
    });
}

function powerText(
    onboarding: Translator,
    reason: ForecastReason,
    { locale, inverterLabel, surface, canWrite }: Options,
) {
    const field = reason.missing_field;
    const pending = surface === "pending" && canWrite;
    const lower = (s: string) => s.toLocaleLowerCase(locale);
    const limit = onboarding("exportLimitLabel");
    const head =
        field === "export_limit"
            ? limit
            : onboarding(
                  field === "licence_power"
                      ? "licensedPowerQuestion"
                      : "unlicensedPowerQuestion",
              );
    const own = reason.code === "missing_inverter_capacity";
    const details = [
        own && pending && inverterLabel ? lower(inverterLabel) : null,
        (
            own
                ? pending && field === "agreement_and_export_limit"
                : field !== "export_limit"
        )
            ? lower(limit)
            : null,
    ]
        .filter(Boolean)
        .join(", ");
    return onboarding("unknownPowerNotice", {
        field: `${locale === "tr" ? head : lower(head)}${details ? ` (${details})` : ""}`,
        pending: pending ? "yes" : "no",
    });
}

function noProductionDataKey(
    reason: ForecastReason,
    canWrite: boolean,
    registration: boolean,
) {
    const { remedy } = reason;
    const readonly = canWrite ? "" : "_readonly";
    switch (remedy) {
        case "production_file":
            return `file${readonly || (reason.after_approval ? "_after_approval" : "")}`;
        case "production_file_or_market_code":
        case null:
        case "market_code":
        case "market_code_connect":
        case "market_code_correct": {
            const base =
                remedy === "production_file_or_market_code" || remedy === null
                    ? "either"
                    : remedy;
            return `${base}${readonly || (registration ? "_direct" : "")}`;
        }
        case "market_code_held":
            return `${remedy}${readonly}`;
        default:
            return `${remedy}`;
    }
}

function reasonText(
    notice: Translator,
    onboarding: Translator,
    reason: ForecastReason,
    options: Options,
) {
    const { surface, canWrite } = options;
    const registration = surface === "pending" || surface === "registration";
    const readonly = canWrite ? "" : "_readonly";
    switch (reason.code) {
        case "gathering_history":
            return reason.progress?.basis === "measured"
                ? progressText(notice, reason.progress, options)
                : notice("gathering_history");
        case "no_production_data":
            return notice(
                `no_production_data_${noProductionDataKey(reason, canWrite, registration)}`,
            );
        case "missing_inverter_capacity":
            return registration && reason.missing_field !== "inverter_capacity"
                ? powerText(onboarding, reason, options)
                : notice(`missing_inverter_capacity${readonly}`);
        case "export_limit_not_known":
            return registration
                ? powerText(onboarding, reason, options)
                : notice(
                      `unknown_export_limit_${canWrite ? "settings" : "readonly"}`,
                  );
        case "unsupported_mounting":
            if (registration && reason.mount_kind === "other")
                return onboarding("otherMountForecastNotice");
            break;
        case "export_limit_zero":
            if (registration)
                return onboarding("zeroExportLimitForecastNotice");
            break;
    }
    return notice(reason.code);
}

export function formatForecastReason(
    config: Translator,
    onboarding: Translator,
    reason: ForecastReason,
    options: Options,
) {
    const notice: Translator = (key, values) =>
        config(`forecastNotice.${key}`, values);
    const message = reasonText(notice, onboarding, reason, options);
    return reason.first_day && !options.omitDatePrefix
        ? notice("datedStepPrefix", {
              date: formatDay(options.locale, reason.first_day, "long"),
              message,
          })
        : message;
}
