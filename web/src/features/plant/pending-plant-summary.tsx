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
import { AssumedBadge } from "@/features/portfolio/assumed-badge";
import {
    REGISTRATION_ANSWER_ROW_ORDER,
    REGISTRATION_ASSUMED_ROW_ORDER,
    capitalizeValue,
    registrationRowLabels,
    type RegistrationSummaryRowKey,
} from "@/features/portfolio/registration-summary-rows";
import { ContactText } from "./contact-text";
import { formatForecastNotice, resolveForecastNotice } from "./forecast-notice";
import { pendingRefusalReasons } from "./pending-refusals";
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

    const currentOf = <T extends { state: string }>(rows?: T[]) =>
        rows?.find((r) => r.state === "current") ?? rows?.[0];
    const currentRow = currentOf(plant.capacity.rows);
    const currentRegime = currentOf(plant.regime?.rows);
    const params = plant.parameters;
    const reasons = pendingRefusalReasons(
        params?.forecast_unavailable_reason ?? null,
        currentRow,
        params?.measurement_basis,
    );
    const lk = currentRegime?.licence_kind;
    const isLicensed = lk === "licensed";
    const codeQueryEnabled = canManage && isLicensed && !plant.market_code;
    const { data: code } = useApiQuery(
        "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/code/",
        { path: scope },
        { enabled: codeQueryEnabled },
    );
    const codeStateKnown = !codeQueryEnabled || !!code;
    const missingMarketCode = !!(
        codeQueryEnabled &&
        code?.connection.state === "none" &&
        code.proposal.state === "none"
    );
    const fmt = format.recorded;
    const arrays = currentRow?.arrays ?? [];
    const [a0, a1] = arrays;
    const units = plant.display_units;
    const formatPower = (mw: number, suffix: "p" | "" | " AC" = ""): string =>
        format.recordedQuantityScaled(
            mw,
            suffix === "p"
                ? units.dc_power
                : suffix === " AC"
                  ? units.ac_power
                  : units.power,
            units.scale,
        );
    const withAssumed = (value: ReactNode, source?: string) =>
        source === "assumed" ? (
            <>
                {value} <AssumedBadge label={onboarding("assumed")} />
            </>
        ) : (
            value
        );

    const isEastWest =
        arrays.length === 2 && a0?.mount === "fixed" && a1?.mount === "fixed";
    const isSingleFixed = arrays.length === 1 && a0?.mount === "fixed";

    const joinNodes = (items: ReactNode[], sep: string) =>
        items.map((item, idx) => (
            <Fragment key={idx}>
                {idx > 0 && sep}
                {item}
            </Fragment>
        ));

    const mountDescription = (): ReactNode => {
        if (!a0) return layout("notSetYet");
        const cardOf = ({ mount, placement }: (typeof arrays)[number]) =>
            mount === "single_axis" || mount === "fixed"
                ? onboarding(
                      `mountCard.${mount === "fixed" ? (placement === "roof" ? "roof" : "ground_fixed") : "tracker"}`,
                  )
                : layout(`mount.${mount}`);
        if (a0.mount === "other")
            return `${onboarding("mountCard.other")}${a0.other_description ? `: ${a0.other_description}` : ""}`;
        if (isEastWest)
            return `${cardOf(a0)} · ${onboarding("directionOption.east_west")}`;
        const tiltOf = (a: (typeof arrays)[number]) =>
            withAssumed(
                capitalizeValue(layout("tilt", { deg: fmt(a.tilt!) }), locale),
                a.field_sources.tilt,
            );
        return joinNodes(
            arrays.map((a) => {
                const {
                    mount,
                    tilt,
                    azimuth: az,
                    position,
                    field_sources: fs,
                } = a;
                return joinNodes(
                    [
                        arrays.length > 1 &&
                            layout("arrayNumber", { number: position }),
                        cardOf(a),
                        !isSingleFixed && tilt != null && tiltOf(a),
                        mount === "fixed" &&
                        (az === null || fs.azimuth === "assumed")
                            ? onboarding("directionNotKnown")
                            : az != null &&
                              withAssumed(
                                  capitalizeValue(
                                      formatLayoutDirection(
                                          { kind: "facing", azimuth: az },
                                          locale,
                                          layout,
                                      ),
                                      locale,
                                  ),
                                  fs.azimuth,
                              ),
                    ].filter(Boolean),
                    " · ",
                );
            }),
            "; ",
        );
    };

    const consumer = currentRegime?.feeds_consumer_at_connection_point;
    const isOwnSite = lk === "unlicensed" && consumer === true;
    const isAllGrid = lk === "unlicensed" && consumer === false;
    const summaryLicenceKind = isLicensed
        ? "licensed"
        : isOwnSite
          ? "unlicensed_own_site"
          : isAllGrid
            ? "unlicensed"
            : null;
    const rowLabels = registrationRowLabels(
        onboarding,
        config,
        layout,
        summaryLicenceKind,
    );
    const exportLimitLabel = rowLabels.export_limit;
    const powerQuestionSubject = rowLabels.permitted_power;

    const lim = currentRow?.export_limit_mw;
    const inv = currentRow?.inverter_capacity_mw;
    const invLabel = rowLabels.inverter_capacity;
    const rowValues: Partial<Record<RegistrationSummaryRowKey, ReactNode>> = {
        location: onboarding("coordinatePair", {
            latitude: fmt(region.latitude),
            longitude: fmt(region.longitude),
        }),
        mount: mountDescription(),
    };
    if (isEastWest && a0 && a1) {
        rowValues.east_west_share = withAssumed(
            `${format.percent(Number(a0.dc_share), 2)} / ${format.percent(Number(a1.dc_share), 2)}`,
            a0.field_sources.dc_share,
        );
    }
    if (currentRow) {
        const {
            dc_capacity_mw: dc,
            field_sources: s,
            storage: { present: st },
            other_generation: { present: og },
        } = currentRow;
        rowValues.dc_power = formatPower(dc, "p");
        if (inv != null) {
            const agreementMw =
                currentRegime?.connection_power_mw ??
                (isOwnSite && s.inverter_capacity_mw === "assumed"
                    ? inv
                    : null);
            if (isOwnSite && agreementMw != null)
                rowValues.permitted_power = formatPower(agreementMw);
            rowValues.inverter_capacity = withAssumed(
                formatPower(inv, " AC"),
                s.inverter_capacity_mw,
            );
        }
        const limitNode = withAssumed(
            lim == null ? layout("notKnown") : formatPower(lim),
            s.export_limit_mw,
        );
        if (s.export_limit_mw !== "assumed" && (isLicensed || isAllGrid))
            rowValues.permitted_power = limitNode;
        else rowValues.export_limit = limitNode;
        if (isOwnSite)
            rowValues.surplus = onboarding(
                `surplusOption.${lim === 0 ? "no" : lim === null ? "not_sure" : "yes"}`,
            );
        if (st != null && og != null)
            rowValues.equipment = onboarding(
                !st && !og
                    ? "equipmentNoneSummary"
                    : `equipmentOption.${st && og ? "both" : st ? "storage" : "other_generation"}`,
            );
    }
    if (params) {
        rowValues.measurement_point = withAssumed(
            config(
                params.measurement_basis === "ac_generation"
                    ? "acGeneration"
                    : "netExport",
            ),
            plant.parameters_revision === 1 && currentRegime
                ? "assumed"
                : undefined,
        );
        rowValues.production_start = format.longDay(params.production_start);
    }
    if (currentRegime) {
        const { seller, seller_other: so, field_sources: rs } = currentRegime;
        const card = isLicensed
            ? "licensed"
            : isOwnSite
              ? "unlicensed_own_site"
              : isAllGrid
                ? "unlicensed_all_grid"
                : null;
        rowValues.licence = card
            ? onboarding(`licenceCard.${card}`)
            : label("LicenceKind", currentRegime.licence_kind);
        rowValues.seller = withAssumed(
            `${label("SellerKind", seller)}${seller === "other" && so ? ` (${so})` : ""}`,
            rs.seller,
        );
        if (currentRegime.grid_level)
            rowValues.grid_level = withAssumed(
                label("GridLevel", currentRegime.grid_level),
                rs.grid_level,
            );
    }
    const tiltRows: Array<[string, ReactNode]> = isEastWest
        ? arrays.flatMap((a) => {
              if (a.tilt == null) return [];
              const side = onboarding(
                  a.azimuth === 90 || a.position === 1
                      ? "eastSide"
                      : "westSide",
              );
              return [
                  [
                      `${side} · ${onboarding("tiltLabel")}`,
                      withAssumed(`${fmt(a.tilt)}°`, a.field_sources.tilt),
                  ] as [string, ReactNode],
              ];
          })
        : isSingleFixed && a0?.tilt != null
          ? [
                [
                    onboarding("tiltLabel"),
                    withAssumed(`${fmt(a0.tilt)}°`, a0.field_sources.tilt),
                ],
            ]
          : [];
    const recordRows: Array<[string, ReactNode]> = [
        ...[
            ...REGISTRATION_ANSWER_ROW_ORDER,
            ...REGISTRATION_ASSUMED_ROW_ORDER.filter(
                (key) => key !== "east_west_share",
            ),
        ].flatMap((key) => {
            const value = rowValues[key];
            return value === undefined
                ? []
                : ([[rowLabels[key], value]] as Array<[string, ReactNode]>);
        }),
        ...tiltRows,
        ...(rowValues.east_west_share !== undefined
            ? ([
                  [rowLabels.east_west_share, rowValues.east_west_share],
              ] as Array<[string, ReactNode]>)
            : []),
    ];

    const missingItems: Array<
        readonly ["export_limit" | "market_code", string]
    > = [
        ...(lim === null &&
        !reasons.includes("unsupported_export_limit") &&
        !(
            isOwnSite &&
            inv === null &&
            reasons.includes("missing_inverter_capacity")
        )
            ? ([["export_limit", exportLimitLabel]] as const)
            : []),
        ...(missingMarketCode
            ? ([["market_code", onboarding("marketCodeLabel")]] as const)
            : []),
    ];

    const openSettings = (view?: "sales") =>
        navigate(
            routes.plant(
                scope.tenant_id,
                scope.region_id,
                "settings",
                view && { view },
            ),
        );
    const openTech = () => openSettings();
    const btn = (
        labelText: string,
        onClick: () => void,
        cls = "text-button",
        aria?: string,
    ) => (
        <button
            type="button"
            className={cls}
            aria-label={aria}
            onClick={onClick}
        >
            {labelText}
        </button>
    );
    const settingsButton = (subject: string, add?: boolean) => {
        const action = onboarding(add ? "add" : "change");
        return btn(
            action,
            openTech,
            undefined,
            onboarding("actionSubject", { action, subject }),
        );
    };

    return (
        <div className="pending-plant-summary">
            {reasons.length ? (
                <Notice>
                    {reasons.map((item) => {
                        const resolved = resolveForecastNotice({
                            reason: item,
                            exportLimitMw: lim,
                            measurementBasis: params?.measurement_basis ?? null,
                            mount: a0?.mount ?? null,
                            canWrite,
                            context: "registration",
                            licenceKind: isOwnSite
                                ? "unlicensed_own_site"
                                : (lk ?? null),
                        });
                        const text = formatForecastNotice(
                            resolved,
                            onboarding,
                            config,
                            locale,
                            invLabel,
                        );
                        if (!text) return null;
                        return canManage && resolved && "field" in resolved ? (
                            <p key={item} className="review-notice-row">
                                <span>{text}</span>
                                {settingsButton(powerQuestionSubject, true)}
                            </p>
                        ) : (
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
            ) : (
                <p className="fine review-footer">
                    {onboarding("reviewFooter")}
                </p>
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
                    {!reasons.length &&
                        codeStateKnown &&
                        !missingMarketCode && <p>{t("forecastsDoNotWait")}</p>}
                    {missingItems.length > 0 && (
                        <ul className="review-not-known-list">
                            {missingItems.map(([key, subject]) => (
                                <li key={key}>
                                    <span className="review-value-row">
                                        <span>
                                            {key === "export_limit"
                                                ? t("missingExportLimit")
                                                : onboarding(
                                                      "notKnown.market_code",
                                                  )}
                                        </span>
                                        {settingsButton(subject, true)}
                                    </span>
                                </li>
                            ))}
                        </ul>
                    )}
                    <div className="button-group">
                        {btn(
                            t("openSales"),
                            () => openSettings("sales"),
                            "button secondary",
                        )}
                        {btn(t("openTechnicalDetails"), openTech)}
                    </div>
                </section>
            )}
        </div>
    );
}
