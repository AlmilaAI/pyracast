"use client";
import { useLocale, useTranslations } from "next-intl";
import type { Plant, PlantScope, Site } from "@/lib/api";
import { useFormat } from "@/lib/format/use-format";
import { useNavigate } from "@/lib/leave-guard";
import { routes } from "@/lib/routes";
import { Notice } from "@/ui/ui";
import { useLabel } from "@/ui/vocabulary";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";
import { plantPowerUnit } from "@/features/portfolio/power-unit-memory";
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
        if (unit === "kW") {
            const kw = Number((mw * 1000).toPrecision(12));
            return `${format.recorded(kw)}\u00a0kW${suffix}`;
        }
        return `${format.recorded(mw)}\u00a0MW${suffix}`;
    };

    const mountDescription = () => {
        const arrays = currentRow?.arrays ?? [];
        if (!arrays.length) return layout("notSetYet");
        const first = arrays[0]!;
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
        if (
            arrays.length === 2 &&
            first.mount === "fixed" &&
            arrays[1]?.mount === "fixed"
        ) {
            const sides = arrays.map((a) => {
                const side = onboarding(
                    a.azimuth === 90 || a.position === 1
                        ? "eastSide"
                        : "westSide",
                );
                return a.tilt !== null
                    ? `${side}: ${layout("tilt", { deg: format.recorded(a.tilt) })}`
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
                        ? layout("tilt", { deg: format.recorded(a.tilt) })
                        : "",
                    a.azimuth !== null
                        ? formatLayoutDirection(
                              { kind: "facing", azimuth: a.azimuth },
                              locale,
                              layout,
                          )
                        : "",
                ]
                    .filter(Boolean)
                    .join(" · "),
            )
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
                                <dt>{onboarding("dcPowerLabel")}</dt>
                                <dd>
                                    {formatPower(
                                        currentRow.dc_capacity_mw,
                                        "p",
                                    )}
                                </dd>
                            </div>
                            <div className="review-row">
                                <dt>{onboarding("exportLimitLabel")}</dt>
                                <dd>
                                    {currentRow.export_limit_mw === null
                                        ? layout("notKnown")
                                        : formatPower(
                                              currentRow.export_limit_mw,
                                              "",
                                          )}
                                </dd>
                            </div>
                            {currentRow.inverter_capacity_mw !== null && (
                                <div className="review-row">
                                    <dt>{layout("inverterCapacity")}</dt>
                                    <dd>
                                        {formatPower(
                                            currentRow.inverter_capacity_mw,
                                            " AC",
                                        )}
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
                        <div className="review-row">
                            <dt>{onboarding("stepHeading.licence")}</dt>
                            <dd>
                                {label(
                                    "LicenceKind",
                                    currentRegime.licence_kind,
                                )}{" "}
                                · {label("SellerKind", currentRegime.seller)}
                            </dd>
                        </div>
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
