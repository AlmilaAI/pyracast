"use client";
import { useLocale, useTranslations } from "next-intl";
import { scaleDecimal } from "@/lib/format/number";
import { useFormat } from "@/lib/format/use-format";
import { contactEmail } from "@/lib/public-metadata";
import type { components } from "@/lib/schema";
import { usePlantUnits } from "@/ui/plant-units";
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

export function InForceLayout({
    row,
    forecastUnavailableReason,
    measurementBasis,
    canEnterInverterCapacity,
}: {
    row: CapacityRow | undefined;
    forecastUnavailableReason: ForecastUnavailableReason | null;
    measurementBasis:
        | components["schemas"]["PlantParametersOutput"]["measurement_basis"]
        | null;
    canEnterInverterCapacity: boolean;
}) {
    const t = useTranslations("PlantLayout");
    const config = useTranslations("PlantConfiguration");
    const locale = useLocale();
    const format = useFormat();
    const units = usePlantUnits();
    const resolvedNotice = resolveForecastNotice({
        reason: forecastUnavailableReason,
        exportLimitMw: row ? row.export_limit_mw : undefined,
        measurementBasis,
        mount: row?.arrays[0]?.mount ?? null,
        canWrite: canEnterInverterCapacity,
        context: "settings",
    });
    const forecastNoticeText =
        resolvedNotice?.namespace === "PlantConfiguration"
            ? config(resolvedNotice.key)
            : null;

    const notice = forecastNoticeText && (
        <p className="field-warning capacity-layout-forecast-notice">
            {forecastNoticeText}
        </p>
    );

    if (!row)
        return (
            <div className="capacity-layout">
                {notice}
                <p className="capacity-layout-empty">{t("notSetYet")}</p>
            </div>
        );

    const {
        storage,
        other_generation: other,
        arrays,
        stations,
        dc_capacity_mw: dc,
        inverter_capacity_mw: inv,
        field_sources: rowSources,
    } = row;
    const fmt = format.recorded;
    const badge = (source: FieldSource | undefined): string =>
        source === "assumed" ? ` ${t("assumedBadge")}` : "";

    const arrayLine = ({
        mount,
        other_description: desc,
        placement,
        dc_share: share,
        position,
        tilt,
        azimuth,
        field_sources: s,
    }: LayoutArray): string => {
        const multiGroup = arrays.length > 1;
        const mountLabel =
            mount === "other" && desc
                ? `${t("mount.other")}: ${desc}`
                : t(`mount.${mount}`);
        const shareValue = Number(share);
        const showShare = multiGroup && Number.isFinite(shareValue);
        return [
            multiGroup && t("arrayNumber", { number: position }),
            `${mountLabel}${badge(s.mount)}`,
            `${t(`placement.${placement}`)}${badge(s.placement)}`,
            showShare &&
                Number.isFinite(dc) &&
                dc > 0 &&
                `${format.computed(scaleDecimal(dc * shareValue, units.scale))}\u00a0${units.dc_power}`,
            showShare && `${format.percent(shareValue, 2)}${badge(s.dc_share)}`,
            tilt !== null && `${t("tilt", { deg: fmt(tilt) })}${badge(s.tilt)}`,
            azimuth !== null &&
                `${formatLayoutDirection({ kind: "facing", azimuth }, locale, t)}${badge(s.azimuth)}`,
        ]
            .filter(Boolean)
            .join(" · ");
    };

    const stationLine = ({
        number,
        name,
        ac_capacity_mw: ac,
        inverter_make: make,
        field_sources: s,
    }: LayoutStation): string =>
        [
            t("stationNumber", { number }),
            name,
            ac !== null &&
                `${format.recordedQuantityScaled(ac, units.ac_power, units.scale)}${badge(s.ac_capacity_mw)}`,
            make,
        ]
            .filter(Boolean)
            .join(" · ");

    const yesNo = (value: boolean) => t(value ? "yes" : "no");
    const equipmentLine = (
        {
            present,
            in_licence: inLic,
            in_market_unit: inMkt,
        }: {
            present: boolean | null;
            in_licence: boolean | null;
            in_market_unit: boolean | null;
        },
        extra: Array<string | false | null | undefined>,
    ): string =>
        present === null
            ? t("notKnownAssumedAbsent")
            : !present
              ? t("none")
              : [
                    t("present"),
                    ...extra,
                    inLic !== null && `${t("inLicence")}: ${yesNo(inLic)}`,
                    inMkt !== null && `${t("inMarketUnit")}: ${yesNo(inMkt)}`,
                ]
                    .filter(Boolean)
                    .join(" · ");

    const {
        power_mw: sp,
        energy_mwh: se,
        coupling: sc,
        charges_from_grid: sg,
    } = storage;
    const { kind: ok, power_mw: op } = other;
    const equipmentRows: Array<[boolean | null, string, string]> = [
        [
            storage.present,
            t("storageOnSite"),
            equipmentLine(storage, [
                sp !== null &&
                    `${t("power")}: ${format.recordedQuantityScaled(sp, units.power, units.scale)}`,
                se !== null &&
                    `${t("energy")}: ${format.recordedQuantityScaled(se, units.energy, units.scale)}`,
                sc !== null && t(`coupling.${sc}`),
                sg !== null && `${t("chargesFromGrid")}: ${yesNo(sg)}`,
            ]),
        ],
        [
            other.present,
            t("otherGenerationOnSite"),
            equipmentLine(other, [
                ok && `${t("type")}: ${ok}`,
                op !== null &&
                    `${t("power")}: ${format.recordedQuantityScaled(op, units.ac_power, units.scale)}`,
            ]),
        ],
    ];

    const arrayDetailRows = ({
        axis_azimuth: axis,
        gcr,
        max_angle: maxAngle,
        backtrack,
        bifacial,
        bifaciality,
        gamma_pdc: gamma,
        thermal_class: thermal,
        field_sources: s,
    }: LayoutArray): Array<[string, string]> => {
        const rows: Array<[string, string]> = [];
        const add = (label: string, text: string, src?: FieldSource) =>
            rows.push([label, `${text}${badge(src)}`]);
        if (axis !== null)
            add(
                t("axis"),
                formatLayoutDirection(
                    { kind: "axis", azimuth: axis },
                    locale,
                    t,
                ),
                s.axis_azimuth,
            );
        if (gcr !== null)
            add(t("groundCoverageRatio"), format.percent(gcr, 2), s.gcr);
        if (maxAngle !== null)
            add(t("rotationLimit"), `${fmt(maxAngle)}°`, s.max_angle);
        if (backtrack !== null)
            add(t("shadeAvoidance"), t(backtrack ? "on" : "off"), s.backtrack);
        if (bifacial !== null) add(t("bifacial"), yesNo(bifacial), s.bifacial);
        if (bifaciality !== null)
            add(t("bifaciality"), fmt(bifaciality), s.bifaciality);
        if (gamma !== null)
            add(
                t("moduleTemperatureCoefficient"),
                t("percentPerDegreeC", {
                    value: fmt(Number((gamma * 100).toFixed(6))),
                }),
                s.gamma_pdc,
            );
        if (thermal !== null)
            add(
                t("mountingVentilation"),
                t(`ventilation.${thermal}`),
                s.thermal_class,
            );
        return rows;
    };

    const arraysWithDetails = arrays
        .map((array) => [array.position, arrayDetailRows(array)] as const)
        .filter(([, rows]) => rows.length > 0);
    const factsCls = "capacity-layout-facts";
    const listCls = "capacity-layout-list";
    const wideCls = "capacity-layout-wide";

    return (
        <div className="capacity-layout">
            {notice}
            <div className="capacity-layout-group">
                <p className="capacity-layout-heading">{t("panelArrays")}</p>
                <ul className={listCls}>
                    {arrays.map((array) => (
                        <li key={array.position}>{arrayLine(array)}</li>
                    ))}
                </ul>
            </div>

            <dl className={factsCls}>
                <div>
                    <dt>{t("inverterCapacity")}</dt>
                    <dd>
                        {inv === null
                            ? t("notKnown")
                            : format.recordedQuantityScaled(
                                  inv,
                                  units.ac_power,
                                  units.scale,
                              )}
                        {badge(rowSources.inverter_capacity_mw)}
                    </dd>
                </div>
                {stations.length > 0 && (
                    <div className={wideCls}>
                        <dt>{t("inverterStations")}</dt>
                        <dd>
                            <ul className={listCls}>
                                {stations.map((station) => (
                                    <li key={station.number}>
                                        {stationLine(station)}
                                    </li>
                                ))}
                            </ul>
                        </dd>
                    </div>
                )}
                {equipmentRows.map(([wide, term, text]) => (
                    <div key={term} className={wide ? wideCls : undefined}>
                        <dt>{term}</dt>
                        <dd>{text}</dd>
                    </div>
                ))}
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
                                {arrays.length > 1 && (
                                    <p className="capacity-layout-sub">
                                        {t("arrayNumber", {
                                            number: position,
                                        })}
                                    </p>
                                )}
                                <dl className={factsCls}>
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

            {[row, ...arrays, ...stations].some((item) =>
                Object.values(item.field_sources).includes("assumed"),
            ) && (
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
