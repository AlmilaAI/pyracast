import type { components } from "@/lib/schema";
import { formatDay } from "@/lib/format/time";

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
    config: Translator,
    p: NonNullable<ForecastReason["progress"]>,
) {
    return config("forecastNotice.gathering_history_progress", {
        days: Math.min(p.meter_days, p.required_meter_days),
        requiredDays: p.required_meter_days,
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

function reasonText(
    config: Translator,
    onboarding: Translator,
    reason: ForecastReason,
    options: Options,
) {
    const { surface, canWrite } = options;
    const registration = surface === "pending" || surface === "registration";
    switch (reason.code) {
        case "gathering_history":
            return reason.progress && reason.progress.meter_days > 0
                ? progressText(config, reason.progress)
                : config("forecastNotice.gathering_history");
        case "no_production_data": {
            const remedy = reason.remedy;
            switch (remedy) {
                case "production_file":
                    if (!canWrite)
                        return config(
                            "forecastNotice.no_production_data_file_readonly",
                        );
                    return config(
                        reason.after_approval
                            ? "forecastNotice.no_production_data_file_after_approval"
                            : "forecastNotice.no_production_data_file",
                    );
                case "production_file_or_market_code":
                case null:
                case "market_code":
                case "market_code_connect":
                case "market_code_correct": {
                    const base =
                        remedy === "production_file_or_market_code" ||
                        remedy === null
                            ? "either"
                            : remedy;
                    const suffix = !canWrite
                        ? "_readonly"
                        : registration
                          ? "_direct"
                          : "";
                    return config(
                        `forecastNotice.no_production_data_${base}${suffix}`,
                    );
                }
                case "market_code_held":
                    return config(
                        `forecastNotice.no_production_data_${remedy}${canWrite ? "" : "_readonly"}`,
                    );
                default:
                    return config(
                        `forecastNotice.no_production_data_${remedy}`,
                    );
            }
        }
        case "missing_inverter_capacity":
            return registration && reason.missing_field !== "inverter_capacity"
                ? powerText(onboarding, reason, options)
                : config(
                      canWrite
                          ? "forecastNotice.missing_inverter_capacity"
                          : "forecastNotice.missing_inverter_capacity_readonly",
                  );
        case "export_limit_not_known":
            return registration
                ? powerText(onboarding, reason, options)
                : config(
                      canWrite
                          ? "forecastNotice.unknown_export_limit_settings"
                          : "forecastNotice.unknown_export_limit_readonly",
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
    return config(`forecastNotice.${reason.code}`);
}

export function sufficientFileRequest(
    reasons: readonly ForecastReason[],
    canWrite: boolean,
) {
    if (!canWrite || reasons.some((reason) => reason.first_day)) return;
    return reasons.find(
        (reason) =>
            reason.code === "no_production_data" &&
            reason.remedy === "production_file",
    );
}

export function formatForecastReason(
    config: Translator,
    onboarding: Translator,
    reason: ForecastReason,
    options: Options,
) {
    const message = reasonText(config, onboarding, reason, options);
    return reason.first_day && !options.omitDatePrefix
        ? config("forecastNotice.datedStepPrefix", {
              date: formatDay(options.locale, reason.first_day, "long"),
              message,
          })
        : message;
}
