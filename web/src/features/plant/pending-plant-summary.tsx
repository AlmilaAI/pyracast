"use client";
import { useLocale, useTranslations } from "next-intl";
import { Fragment } from "react";
import type { Plant, PlantScope, Site } from "@/lib/api";
import { useFormat } from "@/lib/format/use-format";
import { useNavigate } from "@/lib/leave-guard";
import { contactEmail } from "@/lib/public-metadata";
import { routes } from "@/lib/routes";
import { Notice } from "@/ui/ui";
import { useLabel } from "@/ui/vocabulary";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";
import { plantPowerUnit } from "@/features/portfolio/power-unit-memory";
import { resolveForecastNotice } from "./forecast-notice";
import { formatLayoutDirection } from "./workspace/layout-direction";

function ContactLine({ text }: { text: string }) {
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

    const assumedMark = (source: string | undefined): string =>
        source === "assumed" ? ` ${layout("assumedBadge")}` : "";

    const arrays = currentRow?.arrays ?? [];
    const isEastWest =
        arrays.length === 2 &&
        arrays[0]?.mount === "fixed" &&
        arrays[1]?.mount === "fixed";

    const mountDescription = () => {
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
        if (isEastWest) {
            const sides = arrays.map((a) => {
                const side = onboarding(
                    a.azimuth === 90 || a.position === 1
                        ? "eastSide"
                        : "westSide",
                );
                return a.tilt !== null
                    ? `${side}: ${layout("tilt", { deg: format.recorded(a.tilt) })}${assumedMark(a.field_sources.tilt)}`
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
                        ? `${layout("tilt", { deg: format.recorded(a.tilt) })}${assumedMark(a.field_sources.tilt)}`
                        : "",
                    a.azimuth !== null
                        ? `${formatLayoutDirection(
                              { kind: "facing", azimuth: a.azimuth },
                              locale,
                              layout,
                          )}${assumedMark(a.field_sources.azimuth)}`
                        : "",
                ]
                    .filter(Boolean)
                    .join(" · "),
            )
            .join("; ");
    };

    const isOwnSiteFirst =
        currentRegime?.licence_kind === "unlicensed" &&
        currentRegime.feeds_consumer_at_connection_point === true;
    const isAllToGrid =
        currentRegime?.licence_kind === "unlicensed" &&
        currentRegime.feeds_consumer_at_connection_point === false;

    const licenceText = () => {
        if (!currentRegime) return "";
        if (currentRegime.licence_kind === "licensed") {
            return onboarding("licenceCard.licensed");
        }
        if (currentRegime.feeds_consumer_at_connection_point === true) {
            return onboarding("licenceCard.unlicensed_own_site");
        }
        if (currentRegime.feeds_consumer_at_connection_point === false) {
            return onboarding("licenceCard.unlicensed_all_grid");
        }
        return label("LicenceKind", currentRegime.licence_kind);
    };

    const exportLimitLabel = () => {
        if (
            currentRegime?.licence_kind === "licensed" &&
            currentRow?.field_sources.export_limit_mw !== "assumed"
        ) {
            return onboarding("licensedPowerQuestion");
        }
        if (
            isAllToGrid &&
            currentRow?.field_sources.export_limit_mw !== "assumed"
        ) {
            return onboarding("unlicensedPowerQuestion");
        }
        return onboarding("exportLimitLabel");
    };

    const surplusText = () => {
        if (!isOwnSiteFirst || !currentRow) return null;
        if (currentRow.export_limit_mw === 0)
            return onboarding("surplusOption.no");
        if (currentRow.export_limit_mw === null)
            return onboarding("surplusOption.not_sure");
        return onboarding("surplusOption.yes");
    };

    const equipmentText = () => {
        if (!currentRow) return null;
        const storage = currentRow.storage.present;
        const other = currentRow.other_generation.present;
        if (storage === null || other === null) return null;
        if (!storage && !other) return onboarding("equipmentNoneSummary");
        if (storage && other) return onboarding("equipmentOption.both");
        return onboarding(
            storage
                ? "equipmentOption.storage"
                : "equipmentOption.other_generation",
        );
    };

    const surplusValue = surplusText();
    const equipmentValue = equipmentText();

    return (
        <div className="pending-plant-summary">
            {noticeText && (
                <Notice>
                    <p>{noticeText}</p>
                    {reason === "undeclared_array_direction" && (
                        <p>
                            <ContactLine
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
                    <div className="review-row">
                        <dt>{onboarding("location")}</dt>
                        <dd>
                            {onboarding("coordinatePair", {
                                latitude: format.recorded(region.latitude),
                                longitude: format.recorded(region.longitude),
                            })}
                        </dd>
                    </div>
                    <div className="review-row">
                        <dt>{onboarding("stepHeading.mount")}</dt>
                        <dd>{mountDescription()}</dd>
                    </div>
                    {isEastWest && arrays[0] && arrays[1] && (
                        <div className="review-row">
                            <dt>{onboarding("eastWestShareLabel")}</dt>
                            <dd>
                                {format.percent(Number(arrays[0].dc_share), 2)}{" "}
                                /{" "}
                                {format.percent(Number(arrays[1].dc_share), 2)}
                                {arrays[0].field_sources.dc_share ===
                                    "assumed" && (
                                    <span className="assumed-badge">
                                        {onboarding("assumed")}
                                    </span>
                                )}
                            </dd>
                        </div>
                    )}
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
                            {currentRow.inverter_capacity_mw !== null && (
                                <div className="review-row">
                                    <dt>
                                        {isOwnSiteFirst
                                            ? onboarding(
                                                  "unlicensedPowerQuestion",
                                              )
                                            : layout("inverterCapacity")}
                                    </dt>
                                    <dd>
                                        {formatPower(
                                            currentRow.inverter_capacity_mw,
                                            " AC",
                                        )}
                                        {currentRow.field_sources
                                            .inverter_capacity_mw ===
                                            "assumed" && (
                                            <span className="assumed-badge">
                                                {onboarding("assumed")}
                                            </span>
                                        )}
                                    </dd>
                                </div>
                            )}
                            <div className="review-row">
                                <dt>{exportLimitLabel()}</dt>
                                <dd>
                                    {currentRow.export_limit_mw === null
                                        ? layout("notKnown")
                                        : formatPower(
                                              currentRow.export_limit_mw,
                                              "",
                                          )}
                                    {currentRow.field_sources
                                        .export_limit_mw === "assumed" && (
                                        <span className="assumed-badge">
                                            {onboarding("assumed")}
                                        </span>
                                    )}
                                </dd>
                            </div>
                            {surplusValue && (
                                <div className="review-row">
                                    <dt>{onboarding("surplusQuestion")}</dt>
                                    <dd>{surplusValue}</dd>
                                </div>
                            )}
                            {equipmentValue && (
                                <div className="review-row">
                                    <dt>{onboarding("equipmentLabel")}</dt>
                                    <dd>{equipmentValue}</dd>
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
                                <dd>{licenceText()}</dd>
                            </div>
                            <div className="review-row">
                                <dt>{onboarding("assumedSellerLabel")}</dt>
                                <dd>
                                    {label("SellerKind", currentRegime.seller)}
                                    {currentRegime.seller === "other" &&
                                    currentRegime.seller_other
                                        ? ` (${currentRegime.seller_other})`
                                        : ""}
                                    {currentRegime.field_sources.seller ===
                                        "assumed" && (
                                        <span className="assumed-badge">
                                            {onboarding("assumed")}
                                        </span>
                                    )}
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
