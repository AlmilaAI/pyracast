"use client";
import { useLocale, useTranslations } from "next-intl";
import { Fragment } from "react";
import { useFormat } from "@/lib/format/use-format";
import { contactEmail } from "@/lib/public-metadata";
import type { components } from "@/lib/schema";
import {
    resolveForecastNotice,
    type ForecastUnavailableReason,
} from "../forecast-notice";
import type { CapacityRow } from "./capacity-rows";
import { formatLayoutDirection } from "./layout-direction";

type LayoutArray = components["schemas"]["CapacityArrayOutput"];
type LayoutStation = components["schemas"]["CapacityStationOutput"];
type FieldSource = "assumed" | "derived";

function ContactText({ text }: { text: string }) {
    const parts = text.split(contactEmail);
    if (parts.length < 2) return <>{text}</>;
    return (
        <>
            {parts.map((part, index) => (
                <Fragment key={index}>
                    {index > 0 && (
                        <a href={`mailto:${contactEmail}`}>{contactEmail}</a>
                    )}
                    {part}
                </Fragment>
            ))}
        </>
    );
}

function hasAssumedSource(row: CapacityRow): boolean {
    const maps = [
        row.field_sources,
        ...row.arrays.map((array) => array.field_sources),
        ...row.stations.map((station) => station.field_sources),
    ];
    return maps.some((sources) =>
        Object.values(sources).some((source) => source === "assumed"),
    );
}

function arrayHasDetails(array: LayoutArray): boolean {
    return (
        array.axis_azimuth !== null ||
        array.gcr !== null ||
        array.max_angle !== null ||
        array.backtrack !== null ||
        array.bifacial !== null ||
        array.bifaciality !== null ||
        array.gamma_pdc !== null ||
        array.thermal_class !== null
    );
}

export function InForceLayout({
    row,
    forecastUnavailableReason,
    canEnterInverterCapacity,
}: {
    row: CapacityRow | undefined;
    forecastUnavailableReason: ForecastUnavailableReason | null;
    canEnterInverterCapacity: boolean;
}) {
    const t = useTranslations("PlantLayout");
    const config = useTranslations("PlantConfiguration");
    const onboarding = useTranslations("PlantOnboarding");
    const locale = useLocale();
    const format = useFormat();
    const resolvedNotice = resolveForecastNotice({
        reason: forecastUnavailableReason,
        exportLimitMw: row ? row.export_limit_mw : undefined,
        mount: row?.arrays[0]?.mount ?? null,
        canWrite: canEnterInverterCapacity,
        context: "settings",
    });
    const forecastNoticeText = resolvedNotice
        ? resolvedNotice.namespace === "PlantOnboarding"
            ? onboarding(resolvedNotice.key)
            : config(resolvedNotice.key)
        : null;

    if (!row) {
        return (
            <div className="capacity-layout">
                {forecastNoticeText && (
                    <p className="field-warning capacity-layout-forecast-notice">
                        {forecastNoticeText}
                    </p>
                )}
                <p className="capacity-layout-empty">{t("notSetYet")}</p>
            </div>
        );
    }

    const badge = (source: FieldSource | undefined): string =>
        source === "assumed" ? ` ${t("assumedBadge")}` : "";

    const arrayLine = (array: LayoutArray): string => {
        const parts: string[] = [];
        const multiGroup = row.arrays.length > 1;
        if (multiGroup)
            parts.push(t("arrayNumber", { number: array.position }));
        const mountLabel =
            array.mount === "other" && array.other_description
                ? `${t("mount.other")}: ${array.other_description}`
                : t(`mount.${array.mount}`);
        parts.push(`${mountLabel}${badge(array.field_sources.mount)}`);
        parts.push(
            `${t(`placement.${array.placement}`)}${badge(array.field_sources.placement)}`,
        );
        const shareValue = Number(array.dc_share);
        if (multiGroup && Number.isFinite(shareValue)) {
            if (Number.isFinite(row.dc_capacity_mw) && row.dc_capacity_mw > 0) {
                parts.push(
                    `${format.computed(row.dc_capacity_mw * shareValue)}\u00a0MWp`,
                );
            }
            parts.push(
                `${format.percent(shareValue, 2)}${badge(array.field_sources.dc_share)}`,
            );
        }
        if (array.tilt !== null) {
            parts.push(
                `${t("tilt", { deg: format.recorded(array.tilt) })}${badge(array.field_sources.tilt)}`,
            );
        }
        if (array.azimuth !== null) {
            parts.push(
                `${formatLayoutDirection({ kind: "facing", azimuth: array.azimuth }, locale, t)}${badge(array.field_sources.azimuth)}`,
            );
        }
        return parts.join(" · ");
    };

    const stationLine = (station: LayoutStation): string => {
        const parts: string[] = [
            t("stationNumber", { number: station.number }),
        ];
        if (station.name) parts.push(station.name);
        if (station.ac_capacity_mw !== null) {
            parts.push(
                `${format.recorded(station.ac_capacity_mw)}\u00a0MW AC${badge(station.field_sources.ac_capacity_mw)}`,
            );
        }
        if (station.inverter_make) parts.push(station.inverter_make);
        return parts.join(" · ");
    };

    const storageText = (): string => {
        const { storage } = row;
        if (storage.present === null) return t("notKnownAssumedAbsent");
        if (!storage.present) return t("none");
        const parts: string[] = [t("present")];
        if (storage.power_mw !== null) {
            parts.push(
                `${t("power")}: ${format.recorded(storage.power_mw)}\u00a0MW`,
            );
        }
        if (storage.energy_mwh !== null) {
            parts.push(
                `${t("energy")}: ${format.recorded(storage.energy_mwh)}\u00a0MWh`,
            );
        }
        if (storage.coupling !== null) {
            parts.push(t(`coupling.${storage.coupling}`));
        }
        if (storage.charges_from_grid !== null) {
            parts.push(
                `${t("chargesFromGrid")}: ${storage.charges_from_grid ? t("yes") : t("no")}`,
            );
        }
        if (storage.in_licence !== null) {
            parts.push(
                `${t("inLicence")}: ${storage.in_licence ? t("yes") : t("no")}`,
            );
        }
        if (storage.in_market_unit !== null) {
            parts.push(
                `${t("inMarketUnit")}: ${storage.in_market_unit ? t("yes") : t("no")}`,
            );
        }
        return parts.join(" · ");
    };

    const otherGenerationText = (): string => {
        const other = row.other_generation;
        if (other.present === null) return t("notKnownAssumedAbsent");
        if (!other.present) return t("none");
        const parts: string[] = [t("present")];
        if (other.kind) parts.push(`${t("type")}: ${other.kind}`);
        if (other.power_mw !== null) {
            parts.push(
                `${t("power")}: ${format.recorded(other.power_mw)}\u00a0MW AC`,
            );
        }
        if (other.in_licence !== null) {
            parts.push(
                `${t("inLicence")}: ${other.in_licence ? t("yes") : t("no")}`,
            );
        }
        if (other.in_market_unit !== null) {
            parts.push(
                `${t("inMarketUnit")}: ${other.in_market_unit ? t("yes") : t("no")}`,
            );
        }
        return parts.join(" · ");
    };

    const arraysWithDetails = row.arrays.filter(arrayHasDetails);
    const assumedNote = hasAssumedSource(row);

    return (
        <div className="capacity-layout">
            {forecastNoticeText && (
                <p className="field-warning capacity-layout-forecast-notice">
                    {forecastNoticeText}
                </p>
            )}
            <div className="capacity-layout-group">
                <p className="capacity-layout-heading">{t("panelArrays")}</p>
                <ul className="capacity-layout-list">
                    {row.arrays.map((array) => (
                        <li key={array.position}>{arrayLine(array)}</li>
                    ))}
                </ul>
            </div>

            <dl className="capacity-layout-facts">
                <div>
                    <dt>{t("inverterCapacity")}</dt>
                    <dd>
                        {row.inverter_capacity_mw === null
                            ? t("notKnown")
                            : `${format.recorded(row.inverter_capacity_mw)}\u00a0MW AC`}
                        {badge(row.field_sources.inverter_capacity_mw)}
                    </dd>
                </div>
                {row.stations.length > 0 && (
                    <div className="capacity-layout-wide">
                        <dt>{t("inverterStations")}</dt>
                        <dd>
                            <ul className="capacity-layout-list">
                                {row.stations.map((station) => (
                                    <li key={station.number}>
                                        {stationLine(station)}
                                    </li>
                                ))}
                            </ul>
                        </dd>
                    </div>
                )}
                <div
                    className={
                        row.storage.present ? "capacity-layout-wide" : undefined
                    }
                >
                    <dt>{t("storageOnSite")}</dt>
                    <dd>{storageText()}</dd>
                </div>
                <div
                    className={
                        row.other_generation.present
                            ? "capacity-layout-wide"
                            : undefined
                    }
                >
                    <dt>{t("otherGenerationOnSite")}</dt>
                    <dd>{otherGenerationText()}</dd>
                </div>
            </dl>

            {arraysWithDetails.length > 0 && (
                <details className="capacity-layout-details">
                    <summary>{t("details")}</summary>
                    <div className="capacity-layout-detail-body">
                        {arraysWithDetails.map((array) => (
                            <div
                                key={array.position}
                                className="capacity-layout-detail-array"
                            >
                                {row.arrays.length > 1 && (
                                    <p className="capacity-layout-sub">
                                        {t("arrayNumber", {
                                            number: array.position,
                                        })}
                                    </p>
                                )}
                                <dl className="capacity-layout-facts">
                                    {array.axis_azimuth !== null && (
                                        <div>
                                            <dt>{t("axis")}</dt>
                                            <dd>
                                                {`${formatLayoutDirection({ kind: "axis", azimuth: array.axis_azimuth }, locale, t)}${badge(array.field_sources.axis_azimuth)}`}
                                            </dd>
                                        </div>
                                    )}
                                    {array.gcr !== null && (
                                        <div>
                                            <dt>{t("groundCoverageRatio")}</dt>
                                            <dd>
                                                {`${format.percent(array.gcr, 2)}${badge(array.field_sources.gcr)}`}
                                            </dd>
                                        </div>
                                    )}
                                    {array.max_angle !== null && (
                                        <div>
                                            <dt>{t("rotationLimit")}</dt>
                                            <dd>
                                                {`${format.recorded(array.max_angle)}°${badge(array.field_sources.max_angle)}`}
                                            </dd>
                                        </div>
                                    )}
                                    {array.backtrack !== null && (
                                        <div>
                                            <dt>{t("shadeAvoidance")}</dt>
                                            <dd>
                                                {`${array.backtrack ? t("on") : t("off")}${badge(array.field_sources.backtrack)}`}
                                            </dd>
                                        </div>
                                    )}
                                    {array.bifacial !== null && (
                                        <div>
                                            <dt>{t("bifacial")}</dt>
                                            <dd>
                                                {`${array.bifacial ? t("yes") : t("no")}${badge(array.field_sources.bifacial)}`}
                                            </dd>
                                        </div>
                                    )}
                                    {array.bifaciality !== null && (
                                        <div>
                                            <dt>{t("bifaciality")}</dt>
                                            <dd>
                                                {`${format.recorded(array.bifaciality)}${badge(array.field_sources.bifaciality)}`}
                                            </dd>
                                        </div>
                                    )}
                                    {array.gamma_pdc !== null && (
                                        <div>
                                            <dt>
                                                {t(
                                                    "moduleTemperatureCoefficient",
                                                )}
                                            </dt>
                                            <dd>
                                                {`${t("percentPerDegreeC", {
                                                    value: format.recorded(
                                                        Number(
                                                            (
                                                                array.gamma_pdc *
                                                                100
                                                            ).toFixed(6),
                                                        ),
                                                    ),
                                                })}${badge(array.field_sources.gamma_pdc)}`}
                                            </dd>
                                        </div>
                                    )}
                                    {array.thermal_class !== null && (
                                        <div>
                                            <dt>{t("mountingVentilation")}</dt>
                                            <dd>
                                                {`${t(`ventilation.${array.thermal_class}`)}${badge(array.field_sources.thermal_class)}`}
                                            </dd>
                                        </div>
                                    )}
                                </dl>
                            </div>
                        ))}
                    </div>
                </details>
            )}

            {assumedNote && (
                <p className="fine capacity-layout-note">
                    <ContactText
                        text={t("assumedSupportNote", {
                            contact: contactEmail,
                        })}
                    />
                </p>
            )}
        </div>
    );
}
