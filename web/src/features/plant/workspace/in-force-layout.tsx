"use client";
import { useLocale, useTranslations } from "next-intl";
import { useFormat } from "@/lib/format/use-format";
import { contactEmail } from "@/lib/public-metadata";
import type { components } from "@/lib/schema";
import { ContactText } from "../contact-text";
import {
    resolveForecastNotice,
    type ForecastUnavailableReason,
} from "../forecast-notice";
import type { CapacityRow } from "./capacity-rows";
import { formatLayoutDirection } from "./layout-direction";

type LayoutArray = components["schemas"]["CapacityArrayOutput"];
type LayoutStation = components["schemas"]["CapacityStationOutput"];
type FieldSource = "assumed" | "derived";

function hasAssumedSource(row: CapacityRow): boolean {
    return [
        row.field_sources,
        ...row.arrays.map((a) => a.field_sources),
        ...row.stations.map((s) => s.field_sources),
    ].some((sources) => Object.values(sources).includes("assumed"));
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
        const s = array.field_sources;
        const multiGroup = row.arrays.length > 1;
        const mountLabel =
            array.mount === "other" && array.other_description
                ? `${t("mount.other")}: ${array.other_description}`
                : t(`mount.${array.mount}`);
        const shareValue = Number(array.dc_share);
        const showShare = multiGroup && Number.isFinite(shareValue);
        return [
            multiGroup && t("arrayNumber", { number: array.position }),
            `${mountLabel}${badge(s.mount)}`,
            `${t(`placement.${array.placement}`)}${badge(s.placement)}`,
            showShare &&
                Number.isFinite(row.dc_capacity_mw) &&
                row.dc_capacity_mw > 0 &&
                `${format.computed(row.dc_capacity_mw * shareValue)}\u00a0MWp`,
            showShare && `${format.percent(shareValue, 2)}${badge(s.dc_share)}`,
            array.tilt !== null &&
                `${t("tilt", { deg: format.recorded(array.tilt) })}${badge(s.tilt)}`,
            array.azimuth !== null &&
                `${formatLayoutDirection({ kind: "facing", azimuth: array.azimuth }, locale, t)}${badge(s.azimuth)}`,
        ]
            .filter(Boolean)
            .join(" · ");
    };

    const stationLine = (station: LayoutStation): string =>
        [
            t("stationNumber", { number: station.number }),
            station.name,
            station.ac_capacity_mw !== null &&
                `${format.recorded(station.ac_capacity_mw)}\u00a0MW AC${badge(station.field_sources.ac_capacity_mw)}`,
            station.inverter_make,
        ]
            .filter(Boolean)
            .join(" · ");

    const yesNo = (value: boolean) => (value ? t("yes") : t("no"));
    const equipmentLine = (
        spec: {
            present: boolean | null;
            in_licence: boolean | null;
            in_market_unit: boolean | null;
        },
        extra: Array<string | false | null | undefined>,
    ): string =>
        spec.present === null
            ? t("notKnownAssumedAbsent")
            : !spec.present
              ? t("none")
              : [
                    t("present"),
                    ...extra,
                    spec.in_licence !== null &&
                        `${t("inLicence")}: ${yesNo(spec.in_licence)}`,
                    spec.in_market_unit !== null &&
                        `${t("inMarketUnit")}: ${yesNo(spec.in_market_unit)}`,
                ]
                    .filter(Boolean)
                    .join(" · ");

    const { storage, other_generation: other } = row;
    const storageText = equipmentLine(storage, [
        storage.power_mw !== null &&
            `${t("power")}: ${format.recorded(storage.power_mw)}\u00a0MW`,
        storage.energy_mwh !== null &&
            `${t("energy")}: ${format.recorded(storage.energy_mwh)}\u00a0MWh`,
        storage.coupling !== null && t(`coupling.${storage.coupling}`),
        storage.charges_from_grid !== null &&
            `${t("chargesFromGrid")}: ${yesNo(storage.charges_from_grid)}`,
    ]);
    const otherGenerationText = equipmentLine(other, [
        other.kind && `${t("type")}: ${other.kind}`,
        other.power_mw !== null &&
            `${t("power")}: ${format.recorded(other.power_mw)}\u00a0MW AC`,
    ]);

    const arrayDetailRows = (array: LayoutArray): Array<[string, string]> => {
        const s = array.field_sources;
        const rows: Array<[string, string]> = [];
        const add = (label: string, text: string, src?: FieldSource) =>
            rows.push([label, `${text}${badge(src)}`]);
        if (array.axis_azimuth !== null)
            add(
                t("axis"),
                formatLayoutDirection(
                    { kind: "axis", azimuth: array.axis_azimuth },
                    locale,
                    t,
                ),
                s.axis_azimuth,
            );
        if (array.gcr !== null)
            add(t("groundCoverageRatio"), format.percent(array.gcr, 2), s.gcr);
        if (array.max_angle !== null)
            add(
                t("rotationLimit"),
                `${format.recorded(array.max_angle)}°`,
                s.max_angle,
            );
        if (array.backtrack !== null)
            add(
                t("shadeAvoidance"),
                array.backtrack ? t("on") : t("off"),
                s.backtrack,
            );
        if (array.bifacial !== null)
            add(t("bifacial"), yesNo(array.bifacial), s.bifacial);
        if (array.bifaciality !== null)
            add(
                t("bifaciality"),
                format.recorded(array.bifaciality),
                s.bifaciality,
            );
        if (array.gamma_pdc !== null)
            add(
                t("moduleTemperatureCoefficient"),
                t("percentPerDegreeC", {
                    value: format.recorded(
                        Number((array.gamma_pdc * 100).toFixed(6)),
                    ),
                }),
                s.gamma_pdc,
            );
        if (array.thermal_class !== null)
            add(
                t("mountingVentilation"),
                t(`ventilation.${array.thermal_class}`),
                s.thermal_class,
            );
        return rows;
    };

    const arraysWithDetails = row.arrays
        .map((array) => [array.position, arrayDetailRows(array)] as const)
        .filter(([, rows]) => rows.length > 0);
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
                        storage.present ? "capacity-layout-wide" : undefined
                    }
                >
                    <dt>{t("storageOnSite")}</dt>
                    <dd>{storageText}</dd>
                </div>
                <div
                    className={
                        other.present ? "capacity-layout-wide" : undefined
                    }
                >
                    <dt>{t("otherGenerationOnSite")}</dt>
                    <dd>{otherGenerationText}</dd>
                </div>
            </dl>

            {arraysWithDetails.length > 0 && (
                <details className="capacity-layout-details">
                    <summary>{t("details")}</summary>
                    <div className="capacity-layout-detail-body">
                        {arraysWithDetails.map(([position, detailRows]) => (
                            <div
                                key={position}
                                className="capacity-layout-detail-array"
                            >
                                {row.arrays.length > 1 && (
                                    <p className="capacity-layout-sub">
                                        {t("arrayNumber", {
                                            number: position,
                                        })}
                                    </p>
                                )}
                                <dl className="capacity-layout-facts">
                                    {detailRows.map(([term, value]) => (
                                        <div key={term}>
                                            <dt>{term}</dt>
                                            <dd>{value}</dd>
                                        </div>
                                    ))}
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
