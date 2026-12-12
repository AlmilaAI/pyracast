"use client";
import { useLocale, useTranslations } from "next-intl";
import type { Plant, PlantScope, Site } from "@/lib/api";
import { useFormat } from "@/lib/format/use-format";
import { useNavigate } from "@/lib/leave-guard";
import { routes } from "@/lib/routes";
import { Notice } from "@/ui/ui";
import { useLabel } from "@/ui/vocabulary";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";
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
        exportLimitMw: currentRow?.export_limit_mw ?? null,
        mount: currentRow?.arrays[0]?.mount ?? null,
        canWrite,
        context: "registration",
    });
    const noticeText = resolvedNotice
        ? resolvedNotice.namespace === "PlantOnboarding"
            ? onboarding(resolvedNotice.key)
            : config(resolvedNotice.key)
        : null;

    const mountDescription = () => {
        if (!currentRow?.arrays.length) return layout("notSetYet");
        return currentRow.arrays
            .map((array) => {
                const parts: string[] = [];
                if (currentRow.arrays.length > 1) {
                    parts.push(
                        layout("arrayNumber", { number: array.position }),
                    );
                }
                parts.push(
                    array.mount === "other" && array.other_description
                        ? `${layout("mount.other")}: ${array.other_description}`
                        : layout(`mount.${array.mount}`),
                );
                if (array.mount !== "other") {
                    parts.push(layout(`placement.${array.placement}`));
                }
                if (array.tilt !== null) {
                    parts.push(
                        layout("tilt", { deg: format.recorded(array.tilt) }),
                    );
                }
                if (array.azimuth !== null) {
                    parts.push(
                        formatLayoutDirection(
                            { kind: "facing", azimuth: array.azimuth },
                            locale,
                            layout,
                        ),
                    );
                }
                return parts.join(" · ");
            })
            .join("; ");
    };

    return (
        <div className="pending-plant-summary">
            {noticeText && <Notice>{noticeText}</Notice>}

            <section className="panel">
                <h2>{t("submittedRecord")}</h2>
                <dl className="review-grid">
                    <div className="review-row">
                        <dt>{onboarding("location")}</dt>
                        <dd>
                            {format.recorded(region.latitude)}°,{" "}
                            {format.recorded(region.longitude)}°
                        </dd>
                    </div>
                    <div className="review-row">
                        <dt>{onboarding("stepHeading.mount")}</dt>
                        <dd>{mountDescription()}</dd>
                    </div>
                    {currentRow && (
                        <>
                            <div className="review-row">
                                <dt>{config("dcCapacityLabel")}</dt>
                                <dd>
                                    {format.recordedQuantity(
                                        currentRow.dc_capacity_mw,
                                        "MWp",
                                    )}
                                </dd>
                            </div>
                            <div className="review-row">
                                <dt>{config("exportLimitLabel")}</dt>
                                <dd>
                                    {currentRow.export_limit_mw === null
                                        ? layout("notKnown")
                                        : format.recordedQuantity(
                                              currentRow.export_limit_mw,
                                              "MW",
                                          )}
                                </dd>
                            </div>
                            {currentRow.inverter_capacity_mw !== null && (
                                <div className="review-row">
                                    <dt>{layout("inverterCapacity")}</dt>
                                    <dd>
                                        {format.recorded(
                                            currentRow.inverter_capacity_mw,
                                        )}
                                        {"\u00a0MW AC"}
                                    </dd>
                                </div>
                            )}
                        </>
                    )}
                    {plant.parameters && (
                        <>
                            <div className="review-row">
                                <dt>{config("measurementPoint")}</dt>
                                <dd>
                                    {plant.parameters.measurement_basis ===
                                    "ac_generation"
                                        ? config("acGeneration")
                                        : config("netExport")}
                                </dd>
                            </div>
                            <div className="review-row">
                                <dt>{config("productionStart")}</dt>
                                <dd>
                                    {format.longDay(
                                        plant.parameters.production_start,
                                    )}
                                </dd>
                            </div>
                        </>
                    )}
                    {currentRegime && (
                        <>
                            <div className="review-row">
                                <dt>{onboarding("stepHeading.licence")}</dt>
                                <dd>
                                    {label(
                                        "LicenceKind",
                                        currentRegime.licence_kind,
                                    )}{" "}
                                    ·{" "}
                                    {label("SellerKind", currentRegime.seller)}
                                </dd>
                            </div>
                        </>
                    )}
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
                            onClick={() =>
                                navigate(
                                    routes.plant(
                                        scope.tenant_id,
                                        scope.region_id,
                                        "settings",
                                        { view: "sales" },
                                    ),
                                )
                            }
                        >
                            {t("openSales")}
                        </button>
                        <button
                            type="button"
                            className="text-button"
                            onClick={() =>
                                navigate(
                                    routes.plant(
                                        scope.tenant_id,
                                        scope.region_id,
                                        "settings",
                                    ),
                                )
                            }
                        >
                            {t("openTechnicalDetails")}
                        </button>
                    </div>
                </section>
            )}
        </div>
    );
}
