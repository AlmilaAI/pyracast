"use client";
import { useLocale, useTranslations } from "next-intl";
import { Fragment, type ReactNode } from "react";
import type { Plant, PlantScope, Site } from "@/lib/api";
import { useApiQuery } from "@/lib/api/query";
import { useFormat } from "@/lib/format/use-format";
import { useNavigate } from "@/lib/leave-guard";
import { contactEmail } from "@/lib/public-metadata";
import { routes } from "@/lib/routes";
import { Notice } from "@/ui/ui";
import { useLabel } from "@/ui/vocabulary";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";
import { plantPowerUnit } from "@/features/portfolio/power-unit-memory";
import { ContactText } from "./contact-text";
import {
    pendingRefusalReasons,
    resolveForecastNotice,
} from "./forecast-notice";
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
    const reasons = pendingRefusalReasons(
        reason,
        currentRow,
        plant.parameters?.measurement_basis,
    );
    const isLicensed = currentRegime?.licence_kind === "licensed";
    const plantCode = useApiQuery(
        "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/code/",
        { path: scope },
        { enabled: canManage && isLicensed && !plant.market_code },
    );
    const missingMarketCode = Boolean(
        isLicensed &&
        !plant.market_code &&
        (!plantCode.data ||
            (plantCode.data.connection.state === "none" &&
                plantCode.data.proposal.state === "none")),
    );

    const unit = plantPowerUnit(
        plant.id,
        currentRow?.arrays[0]?.placement === "roof" ? "kW" : "MW",
    );
    const formatPower = (mw: number, suffix: "p" | "" | " AC"): string => {
        const value = unit === "kW" ? Number((mw * 1000).toPrecision(12)) : mw;
        return `${format.recorded(value)}\u00a0${unit}${suffix}`;
    };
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

    const joinNodes = (items: ReactNode[], sep: string) =>
        items.map((item, idx) => (
            <Fragment key={idx}>
                {idx > 0 && sep}
                {item}
            </Fragment>
        ));

    const mountDescription = (): ReactNode => {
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
            return (
                <>
                    {cardOf(first)}
                    {" · "}
                    {joinNodes(
                        arrays.map((a) => {
                            const side = onboarding(
                                a.azimuth === 90 || a.position === 1
                                    ? "eastSide"
                                    : "westSide",
                            );
                            return a.tilt !== null
                                ? withAssumed(
                                      `${side}: ${layout("tilt", { deg: format.recorded(a.tilt) })}`,
                                      a.field_sources.tilt,
                                  )
                                : side;
                        }),
                        ", ",
                    )}
                </>
            );
        }
        return joinNodes(
            arrays.map((a) => {
                const parts: ReactNode[] = [];
                if (arrays.length > 1)
                    parts.push(layout("arrayNumber", { number: a.position }));
                parts.push(cardOf(a));
                if (a.tilt !== null)
                    parts.push(
                        withAssumed(
                            layout("tilt", { deg: format.recorded(a.tilt) }),
                            a.field_sources.tilt,
                        ),
                    );
                if (a.azimuth !== null)
                    parts.push(
                        withAssumed(
                            formatLayoutDirection(
                                { kind: "facing", azimuth: a.azimuth },
                                locale,
                                layout,
                            ),
                            a.field_sources.azimuth,
                        ),
                    );
                return joinNodes(parts, " · ");
            }),
            "; ",
        );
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
            const agreementMw =
                currentRegime?.connection_power_mw ??
                (isOwnSite &&
                currentRow.field_sources.inverter_capacity_mw === "assumed"
                    ? currentRow.inverter_capacity_mw
                    : null);
            if (isOwnSite && agreementMw !== null) {
                recordRows.push([
                    onboarding("unlicensedPowerQuestion"),
                    formatPower(agreementMw, ""),
                ]);
            }
            recordRows.push([
                layout("inverterCapacity"),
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
                withAssumed(
                    config(
                        plant.parameters.measurement_basis === "ac_generation"
                            ? "acGeneration"
                            : "netExport",
                    ),
                    plant.parameters_revision === 1 && currentRegime
                        ? "assumed"
                        : undefined,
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

    const missingItems: Array<
        readonly [
            "inverter_capacity" | "export_limit" | "market_code",
            string,
        ]
    > = [];
    if (isOwnSite && currentRow?.inverter_capacity_mw === null)
        missingItems.push(["inverter_capacity", layout("inverterCapacity")]);
    if (currentRow && currentRow.export_limit_mw === null)
        missingItems.push(["export_limit", onboarding("exportLimitLabel")]);
    if (missingMarketCode)
        missingItems.push(["market_code", onboarding("marketCodeLabel")]);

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
            {reasons.length > 0 && (
                <Notice>
                    {reasons.map((item) => {
                        const resolved = resolveForecastNotice({
                            reason: item,
                            exportLimitMw: currentRow
                                ? currentRow.export_limit_mw
                                : undefined,
                            mount: currentRow?.arrays[0]?.mount ?? null,
                            canWrite,
                            context: "registration",
                        });
                        if (!resolved) return null;
                        const text =
                            resolved.namespace === "PlantOnboarding"
                                ? onboarding(resolved.key)
                                : config(resolved.key);
                        return (
                            <Fragment key={item}>
                                <p>{text}</p>
                                {item === "undeclared_array_direction" && (
                                    <p>
                                        <ContactText
                                            text={t("directionSupportAction", {
                                                contact: contactEmail,
                                            })}
                                        />
                                    </p>
                                )}
                            </Fragment>
                        );
                    })}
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
                    {reasons.length === 0 && !missingMarketCode && (
                        <p>{t("forecastsDoNotWait")}</p>
                    )}
                    {missingItems.length > 0 && (
                        <ul className="review-not-known-list">
                            {missingItems.map(([key, subject]) => (
                                <li key={key}>
                                    <span className="review-value-row">
                                        <span>
                                            {onboarding(`notKnown.${key}`)}
                                        </span>
                                        <button
                                            type="button"
                                            className="text-button"
                                            aria-label={onboarding(
                                                "changeSubject",
                                                { subject },
                                            )}
                                            onClick={() => openSettings()}
                                        >
                                            {onboarding("change")}
                                        </button>
                                    </span>
                                </li>
                            ))}
                        </ul>
                    )}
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
