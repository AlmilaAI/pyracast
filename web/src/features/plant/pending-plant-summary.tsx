"use client";
import { useLocale, useTranslations } from "next-intl";
import type { ReactNode } from "react";
import type { Plant, PlantScope, Site } from "@/lib/api";
import { useFormat } from "@/lib/format/use-format";
import { useNavigate } from "@/lib/leave-guard";
import { contactEmail } from "@/lib/public-metadata";
import { routes } from "@/lib/routes";
import { Notice } from "@/ui/ui";
import { useLabel } from "@/ui/vocabulary";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";
import { plantPowerUnit } from "@/features/portfolio/power-unit-memory";
import { ContactText } from "./contact-text";
import { resolveForecastNotice } from "./forecast-notice";
import { formatLayoutDirection } from "./workspace/layout-direction";

export function PendingPlantSummary({
    plant,
    region,
    scope,
}: {
    plant: Plant;
    region: Site;
    scope: PlantScope;
}) {
    const t = useTranslations("PendingPlant");
    const onboarding = useTranslations("PlantOnboarding");
    const config = useTranslations("PlantConfiguration");
    const layout = useTranslations("PlantLayout");
    const locale = useLocale();
    const format = useFormat();
    const label = useLabel();
    const navigate = useNavigate();
    const { manage: canManage, write: canWrite } = useWorkspaceCapabilities();

    const currentRow =
        plant.capacity.rows.find((row) => row.state === "current") ??
        plant.capacity.rows[0];
    const currentRegime =
        plant.regime?.rows.find((row) => row.state === "current") ??
        plant.regime?.rows[0];
    const reason = plant.parameters?.forecast_unavailable_reason ?? null;
    const resolvedNotice = resolveForecastNotice({
        reason,
        exportLimitMw: currentRow ? currentRow.export_limit_mw : undefined,
        mount: currentRow?.arrays[0]?.mount ?? null,
        canWrite,
        context: "registration",
    });
    const noticeText = resolvedNotice
        ? resolvedNotice.namespace === "PlantOnboarding"
            ? onboarding(resolvedNotice.key)
            : config(resolvedNotice.key)
        : null;

    const unit = plantPowerUnit(
        plant.id,
        currentRow?.arrays[0]?.placement === "roof" ? "kW" : "MW",
    );
    const formatPower = (mw: number, suffix: "p" | "" | " AC"): string => {
        const value = unit === "kW" ? Number((mw * 1000).toPrecision(12)) : mw;
        return `${format.recorded(value)}\u00a0${unit}${suffix}`;
    };
    const mark = (source: string | undefined) =>
        source === "assumed" ? ` ${layout("assumedBadge")}` : "";
    const withAssumed = (value: ReactNode, source: string | undefined) => (
        <>
            {value}
            {source === "assumed" && (
                <span className="assumed-badge">{onboarding("assumed")}</span>
            )}
        </>
    );

    const arrays = currentRow?.arrays ?? [];
    const isEastWest =
        arrays.length === 2 &&
        arrays[0]?.mount === "fixed" &&
        arrays[1]?.mount === "fixed";

    const mountDescription = () => {
        const first = arrays[0];
        if (!first) return layout("notSetYet");
        const cardOf = (a: (typeof arrays)[number]) =>
            a.mount === "single_axis"
                ? onboarding("mountCard.tracker")
                : a.mount === "fixed"
                  ? onboarding(
                        a.placement === "roof"
                            ? "mountCard.roof"
                            : "mountCard.ground_fixed",
                    )
                  : layout(`mount.${a.mount}`);
        if (first.mount === "other") {
            return first.other_description
                ? `${onboarding("mountCard.other")}: ${first.other_description}`
                : onboarding("mountCard.other");
        }
        if (isEastWest) {
            const sides = arrays.map((a) => {
                const side = onboarding(
                    a.azimuth === 90 || a.position === 1
                        ? "eastSide"
                        : "westSide",
                );
                return a.tilt !== null
                    ? `${side}: ${layout("tilt", { deg: format.recorded(a.tilt) })}${mark(a.field_sources.tilt)}`
                    : side;
            });
            return `${cardOf(first)} · ${sides.join(", ")}`;
        }
        return arrays
            .map((a) =>
                [
                    arrays.length > 1
                        ? layout("arrayNumber", { number: a.position })
                        : "",
                    cardOf(a),
                    a.tilt !== null
                        ? `${layout("tilt", { deg: format.recorded(a.tilt) })}${mark(a.field_sources.tilt)}`
                        : "",
                    a.azimuth !== null
                        ? `${formatLayoutDirection(
                              { kind: "facing", azimuth: a.azimuth },
                              locale,
                              layout,
                          )}${mark(a.field_sources.azimuth)}`
                        : "",
                ]
                    .filter(Boolean)
                    .join(" · "),
            )
            .join("; ");
    };

    const isOwnSite =
        currentRegime?.licence_kind === "unlicensed" &&
        currentRegime.feeds_consumer_at_connection_point === true;
    const isAllGrid =
        currentRegime?.licence_kind === "unlicensed" &&
        currentRegime.feeds_consumer_at_connection_point === false;

    const recordRows: Array<[string, ReactNode]> = [
        [
            onboarding("location"),
            onboarding("coordinatePair", {
                latitude: format.recorded(region.latitude),
                longitude: format.recorded(region.longitude),
            }),
        ],
        [onboarding("stepHeading.mount"), mountDescription()],
    ];
    if (isEastWest && arrays[0] && arrays[1]) {
        recordRows.push([
            onboarding("eastWestShareLabel"),
            withAssumed(
                `${format.percent(Number(arrays[0].dc_share), 2)} / ${format.percent(Number(arrays[1].dc_share), 2)}`,
                arrays[0].field_sources.dc_share,
            ),
        ]);
    }
    if (currentRow) {
        recordRows.push([
            onboarding("dcPowerLabel"),
            formatPower(currentRow.dc_capacity_mw, "p"),
        ]);
        if (currentRow.inverter_capacity_mw !== null) {
            recordRows.push([
                isOwnSite
                    ? onboarding("unlicensedPowerQuestion")
                    : layout("inverterCapacity"),
                withAssumed(
                    formatPower(currentRow.inverter_capacity_mw, " AC"),
                    currentRow.field_sources.inverter_capacity_mw,
                ),
            ]);
        }
        const limitLabel =
            currentRow.field_sources.export_limit_mw !== "assumed" &&
            currentRegime?.licence_kind === "licensed"
                ? onboarding("licensedPowerQuestion")
                : currentRow.field_sources.export_limit_mw !== "assumed" &&
                    isAllGrid
                  ? onboarding("unlicensedPowerQuestion")
                  : onboarding("exportLimitLabel");
        recordRows.push([
            limitLabel,
            withAssumed(
                currentRow.export_limit_mw === null
                    ? layout("notKnown")
                    : formatPower(currentRow.export_limit_mw, ""),
                currentRow.field_sources.export_limit_mw,
            ),
        ]);
        if (isOwnSite) {
            recordRows.push([
                onboarding("surplusQuestion"),
                onboarding(
                    currentRow.export_limit_mw === 0
                        ? "surplusOption.no"
                        : currentRow.export_limit_mw === null
                          ? "surplusOption.not_sure"
                          : "surplusOption.yes",
                ),
            ]);
        }
        const storage = currentRow.storage.present;
        const other = currentRow.other_generation.present;
        if (storage !== null && other !== null) {
            recordRows.push([
                onboarding("equipmentLabel"),
                !storage && !other
                    ? onboarding("equipmentNoneSummary")
                    : onboarding(
                          storage && other
                              ? "equipmentOption.both"
                              : storage
                                ? "equipmentOption.storage"
                                : "equipmentOption.other_generation",
                      ),
            ]);
        }
    }
    if (plant.parameters) {
        recordRows.push(
            [
                config("measurementPoint"),
                config(
                    plant.parameters.measurement_basis === "ac_generation"
                        ? "acGeneration"
                        : "netExport",
                ),
            ],
            [
                config("productionStart"),
                format.longDay(plant.parameters.production_start),
            ],
        );
    }
    if (currentRegime) {
        const licenceText =
            currentRegime.licence_kind === "licensed"
                ? onboarding("licenceCard.licensed")
                : isOwnSite
                  ? onboarding("licenceCard.unlicensed_own_site")
                  : isAllGrid
                    ? onboarding("licenceCard.unlicensed_all_grid")
                    : label("LicenceKind", currentRegime.licence_kind);
        recordRows.push(
            [onboarding("stepHeading.licence"), licenceText],
            [
                onboarding("assumedSellerLabel"),
                withAssumed(
                    `${label("SellerKind", currentRegime.seller)}${
                        currentRegime.seller === "other" &&
                        currentRegime.seller_other
                            ? ` (${currentRegime.seller_other})`
                            : ""
                    }`,
                    currentRegime.field_sources.seller,
                ),
            ],
        );
    }

    const openSettings = (view?: "sales") =>
        navigate(
            routes.plant(
                scope.tenant_id,
                scope.region_id,
                "settings",
                view ? { view } : undefined,
            ),
        );

    return (
        <div className="pending-plant-summary">
            {noticeText && (
                <Notice>
                    <p>{noticeText}</p>
                    {reason === "undeclared_array_direction" && (
                        <p>
                            <ContactText
                                text={t("directionSupportAction", {
                                    contact: contactEmail,
                                })}
                            />
                        </p>
                    )}
                </Notice>
            )}

            <section className="panel">
                <h2>{t("submittedRecord")}</h2>
                <dl className="review-grid">
                    {recordRows.map(([term, value]) => (
                        <div key={term} className="review-row">
                            <dt>{term}</dt>
                            <dd>{value}</dd>
                        </div>
                    ))}
                </dl>
            </section>

            {canManage && (
                <section className="panel">
                    <h2>{t("completeRecordTitle")}</h2>
                    <p>{t("completeRecordBody")}</p>
                    {reason === null && <p>{t("forecastsDoNotWait")}</p>}
                    <div className="button-group">
                        <button
                            type="button"
                            className="button secondary"
                            onClick={() => openSettings("sales")}
                        >
                            {t("openSales")}
                        </button>
                        <button
                            type="button"
                            className="text-button"
                            onClick={() => openSettings()}
                        >
                            {t("openTechnicalDetails")}
                        </button>
                    </div>
                </section>
            )}
        </div>
    );
}
