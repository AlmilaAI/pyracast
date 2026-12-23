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

export function unknownPowerText(
    onboarding: Translator,
    reason: Pick<ForecastReason, "code" | "missing_field">,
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
                    return config(
                        !canWrite
                            ? "forecastNotice.no_production_data_file_readonly"
                            : !reason.after_approval
                              ? "forecastNotice.no_production_data"
                              : surface === "registration"
                                ? "forecastNotice.no_production_data_file_after_sending"
                                : "forecastNotice.no_production_data_file_after_approval",
                    );
                case "production_file_or_market_code":
                case null:
                case "market_code":
                    if (!canWrite || registration)
                        return config(
                            `forecastNotice.no_production_data_${remedy === "market_code" ? remedy : "either"}${canWrite ? "_direct" : "_readonly"}`,
                        );
                    return config("forecastNotice.no_production_data");
                case "production_file_received":
                    return config(
                        `forecastNotice.no_production_data_${remedy}${surface === "pending" || reason.after_approval ? "_pending" : ""}`,
                    );
                case "market_code_connect":
                case "market_code_correct":
                    return config(
                        `forecastNotice.no_production_data_${remedy}${!canWrite ? "_readonly" : registration ? "_direct" : ""}`,
                    );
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
                ? unknownPowerText(onboarding, reason, options)
                : config(
                      canWrite
                          ? "forecastNotice.missing_inverter_capacity"
                          : "forecastNotice.missing_inverter_capacity_readonly",
                  );
        case "export_limit_not_known":
            return registration
                ? unknownPowerText(onboarding, reason, options)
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

export const asksForFile = ({ code, remedy }: ForecastReason) =>
    code === "no_production_data" &&
    (remedy === "production_file" ||
        remedy === "production_file_or_market_code");

/** Whether a new plant's production comes by file, asked for or already received. */
export const takesFile = (reason: ForecastReason) =>
    asksForFile(reason) || reason.remedy === "production_file_received";

export function sufficientFileRequest(
    reasons: readonly ForecastReason[],
    canWrite: boolean,
) {
    if (!canWrite || reasons.some((reason) => reason.first_day)) return;
    return reasons.find(asksForFile);
}

type ProductionAction =
    "add_code" | "confirm_code" | "check_code" | "upload_file";

const productionActions: Partial<
    Record<NonNullable<ForecastReason["remedy"]>, readonly ProductionAction[]>
> = {
    market_code: ["add_code"],
    market_code_connect: ["confirm_code"],
    market_code_correct: ["check_code"],
    production_file: ["upload_file"],
    production_file_or_market_code: ["add_code", "upload_file"],
};

/** What the administrator of an approved plant can do about its missing production. */
export function productionActionsFor({
    code,
    remedy,
    after_approval,
}: ForecastReason): readonly ProductionAction[] {
    return code === "no_production_data" && !after_approval
        ? (productionActions[remedy ?? "production_file_or_market_code"] ?? [])
        : [];
}

const weatherReasons: readonly ForecastReason["code"][] = [
    "waiting_for_weather_data",
    "downloading_weather_history",
];

/** Weather that is still on its way is no news while the reader is asked for something. */
export function reasonsToShow(reasons: readonly ForecastReason[]) {
    return reasons.some((reason) => reason.actor === "workspace_admin")
        ? reasons.filter((reason) => !weatherReasons.includes(reason.code))
        : reasons;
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
