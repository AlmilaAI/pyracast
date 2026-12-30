"use client";
import { useLocale, useTranslations } from "next-intl";
import { Fragment, type ReactNode } from "react";
import type { Plant, PlantScope, Site } from "@/lib/api";
import { useFormat } from "@/lib/format/use-format";
import { useNavigate } from "@/lib/leave-guard";
import { contactEmail } from "@/lib/public-metadata";
import { routes } from "@/lib/routes";
import { AppLink } from "@/ui/app-link";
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
import { ContactText } from "@/ui/contact-email";
import { FirstEmailAtApproval } from "./first-email-at-approval";
import { ForecastNoticeLine } from "./forecast-notice-line";
import { UnlicensedMeteringChecklist } from "./unlicensed-metering-checklist";
import {
    asksForFileNow,
    formatForecastReason,
    sufficientFileRequest,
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
    const forecast = useTranslations("Forecast");
    const onboarding = useTranslations("PlantOnboarding");
    const config = useTranslations("PlantConfiguration");
    const plantCode = useTranslations("PlantCode");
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
    const reasons =
        params?.forecast_reasons.filter(
            (reason) => reason.code !== "in_review",
        ) ?? [];
    const fileRequest = sufficientFileRequest(reasons, canWrite);
    const inReview = plant.readings_unavailable
        ? region.status === "pending"
        : params?.forecast_reasons.some(
              (reason) => reason.code === "in_review",
          );
    const lk = currentRegime?.licence_kind;
    const isLicensed = lk === "licensed";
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
            mount === "dual_axis"
                ? onboarding("mountCard.dual_axis")
                : mount === "single_axis" || mount === "fixed"
                  ? onboarding(
                        `mountCard.${mount === "fixed" ? (placement === "roof" ? "roof" : "ground_fixed") : "tracker"}`,
                    )
                  : capitalizeValue(layout(`mount.${mount}`), locale);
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

    const lim = currentRow?.export_limit_mw;
    const inv = currentRow?.inverter_capacity_mw;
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
        const agreementMw = currentRegime?.connection_power_mw;
        if (isOwnSite && agreementMw != null)
            rowValues.permitted_power = formatPower(agreementMw);
        if (inv != null)
            rowValues.inverter_capacity = withAssumed(
                formatPower(inv, " AC"),
                s.inverter_capacity_mw,
            );
        if (isOwnSite && lim === 0)
            rowValues.zero_export = onboarding("zeroExportOption.yes");
        else if (lim != null)
            rowValues[
                isLicensed || isAllGrid ? "permitted_power" : "export_limit"
            ] = formatPower(lim);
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

    const settingsButton = (subject: string, action: string, fragment = "") => (
        <button
            type="button"
            className="text-button"
            aria-label={onboarding("actionSubject", { action, subject })}
            onClick={() =>
                navigate(
                    `${routes.plant(
                        scope.tenant_id,
                        scope.region_id,
                        "settings",
                        {
                            view: "configuration",
                        },
                    )}${fragment}`,
                )
            }
        >
            {action}
        </button>
    );

    return (
        <div className="pending-plant-summary">
            {inReview && (
                <p>
                    {t(canManage ? "inReview" : "inReviewReadonly")}
                    {!region.reminder && <FirstEmailAtApproval scope={scope} />}
                </p>
            )}
            {plant.readings_unavailable && (
                <Notice>{forecast("waitUnavailable")}</Notice>
            )}
            {reasons.length > 0 && (
                <Notice>
                    {reasons.map((item) => {
                        const text = formatForecastReason(
                            config,
                            onboarding,
                            item,
                            {
                                surface: "pending",
                                canWrite,
                                locale,
                            },
                        );
                        const power =
                            item.code === "missing_inverter_capacity"
                                ? rowLabels.inverter_capacity
                                : item.code === "export_limit_not_known"
                                  ? rowLabels.permitted_power
                                  : undefined;
                        const market =
                            item.remedy &&
                            [
                                "market_code",
                                "market_code_connect",
                                "market_code_correct",
                                "production_file_or_market_code",
                            ].includes(item.remedy);
                        return canManage && (power || market) ? (
                            <p key={item.code} className="review-notice-row">
                                <span>{text}</span>
                                {settingsButton(
                                    power ?? onboarding("marketCodeLabel"),
                                    item.remedy === "market_code_connect"
                                        ? plantCode("connect")
                                        : onboarding(
                                              item.remedy ===
                                                  "market_code_correct"
                                                  ? "change"
                                                  : "add",
                                          ),
                                    market ? "#plant-code" : "",
                                )}
                            </p>
                        ) : (
                            <Fragment key={item.code}>
                                <ForecastNoticeLine reason={item} text={text} />
                                {item === fileRequest && (
                                    <>
                                        <p className="fine">
                                            {config(
                                                "forecastNotice.production_file_length",
                                            )}
                                        </p>
                                        {!item.after_approval &&
                                            lk === "unlicensed" && (
                                                <UnlicensedMeteringChecklist
                                                    basis={
                                                        params?.measurement_basis
                                                    }
                                                />
                                            )}
                                    </>
                                )}
                                {item.code === "undeclared_array_direction" &&
                                    canWrite && (
                                        <p>
                                            <ContactText
                                                text={t(
                                                    "directionSupportAction",
                                                    {
                                                        contact: contactEmail,
                                                    },
                                                )}
                                            />
                                        </p>
                                    )}
                            </Fragment>
                        );
                    })}
                    {canWrite &&
                        !plant.readings_unavailable &&
                        reasons.some(asksForFileNow) && (
                            <p>
                                <AppLink
                                    href={routes.productionImport(
                                        scope.tenant_id,
                                        scope.region_id,
                                    )}
                                >
                                    {config("forecastNotice.upload_file")}
                                </AppLink>
                            </p>
                        )}
                </Notice>
            )}
            {!reasons.some(
                (item) => item.remedy !== "market_code_checking_agreed",
            ) &&
                inReview &&
                lk !== "unlicensed" && (
                    <>
                        <p>{t("automaticMarketReadings")}</p>
                        <p className="fine review-footer">
                            {onboarding("reviewFooter")}
                        </p>
                    </>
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
        </div>
    );
}
