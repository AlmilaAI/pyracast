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
import {
    plantPowerUnit,
    wasCreatedSeveralDirections,
} from "@/features/portfolio/power-unit-memory";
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
    const codeStateKnown = !codeQueryEnabled || Boolean(code);
    const missingMarketCode = Boolean(
        codeQueryEnabled &&
        code?.connection.state === "none" &&
        code.proposal.state === "none",
    );
    const severalDirections = wasCreatedSeveralDirections(plant.id);
    const fmt = format.recorded;
    const arrays = currentRow?.arrays ?? [];
    const unit = plantPowerUnit(
        plant.id,
        arrays[0]?.placement === "roof" ? "kW" : "MW",
    );
    const formatPower = (mw: number, suffix: "p" | "" | " AC"): string =>
        `${fmt(unit === "kW" ? Number((mw * 1000).toPrecision(12)) : mw)}\u00a0${unit}${suffix}`;
    const withAssumed = (value: ReactNode, source: string | undefined) => (
        <>
            {value}
            {source === "assumed" && (
                <span className="assumed-badge">{onboarding("assumed")}</span>
            )}
        </>
    );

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
        const cardOf = ({ mount, placement }: (typeof arrays)[number]) =>
            mount === "single_axis" || mount === "fixed"
                ? onboarding(
                      `mountCard.${mount === "single_axis" ? "tracker" : placement === "roof" ? "roof" : "ground_fixed"}`,
                  )
                : layout(`mount.${mount}`);
        if (first.mount === "other")
            return `${onboarding("mountCard.other")}${first.other_description ? `: ${first.other_description}` : ""}`;
        const tiltOf = (a: (typeof arrays)[number], prefix = "") =>
            withAssumed(
                `${prefix}${layout("tilt", { deg: fmt(a.tilt!) })}`,
                a.field_sources.tilt,
            );
        if (isEastWest)
            return joinNodes(
                [
                    cardOf(first),
                    joinNodes(
                        arrays.map((a) => {
                            const side = onboarding(
                                a.azimuth === 90 || a.position === 1
                                    ? "eastSide"
                                    : "westSide",
                            );
                            return a.tilt !== null
                                ? tiltOf(a, `${side}: `)
                                : side;
                        }),
                        ", ",
                    ),
                ],
                " · ",
            );
        return joinNodes(
            arrays.map((a) => {
                const { mount, tilt, azimuth, position, field_sources: fs } = a;
                return joinNodes(
                    [
                        arrays.length > 1 &&
                            layout("arrayNumber", { number: position }),
                        cardOf(a),
                        tilt !== null && tiltOf(a),
                        mount === "fixed" &&
                        (azimuth === null || fs.azimuth === "assumed")
                            ? onboarding(
                                  severalDirections
                                      ? "severalDirectionsNotKnown"
                                      : "directionNotKnown",
                              )
                            : azimuth !== null &&
                              withAssumed(
                                  formatLayoutDirection(
                                      { kind: "facing", azimuth },
                                      locale,
                                      layout,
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
    const exportLimitLabel = onboarding("exportLimitLabel");
    const powerQuestionSubject = isLicensed
        ? onboarding("licensedPowerQuestion")
        : isAllGrid || isOwnSite
          ? onboarding("unlicensedPowerQuestion")
          : exportLimitLabel;

    const recordRows: Array<[string, ReactNode]> = [
        [
            onboarding("location"),
            onboarding("coordinatePair", {
                latitude: fmt(region.latitude),
                longitude: fmt(region.longitude),
            }),
        ],
        [onboarding("stepHeading.mount"), mountDescription()],
    ];
    const addRow = (term: string, value: ReactNode) =>
        recordRows.push([term, value]);
    if (isEastWest && arrays[0] && arrays[1])
        addRow(
            onboarding("eastWestShareLabel"),
            withAssumed(
                `${format.percent(Number(arrays[0].dc_share), 2)} / ${format.percent(Number(arrays[1].dc_share), 2)}`,
                arrays[0].field_sources.dc_share,
            ),
        );
    const lim = currentRow?.export_limit_mw;
    const inv = currentRow?.inverter_capacity_mw;
    const invLabel = layout("inverterCapacity");
    if (currentRow) {
        const {
            dc_capacity_mw: dc,
            field_sources: s,
            storage,
            other_generation: other,
        } = currentRow;
        addRow(onboarding("dcPowerLabel"), formatPower(dc, "p"));
        if (inv !== null && inv !== undefined) {
            const agreementMw =
                currentRegime?.connection_power_mw ??
                (isOwnSite && s.inverter_capacity_mw === "assumed"
                    ? inv
                    : null);
            if (isOwnSite && agreementMw !== null)
                addRow(powerQuestionSubject, formatPower(agreementMw, ""));
            addRow(
                invLabel,
                withAssumed(formatPower(inv, " AC"), s.inverter_capacity_mw),
            );
        }
        addRow(
            s.export_limit_mw !== "assumed" && (isLicensed || isAllGrid)
                ? powerQuestionSubject
                : exportLimitLabel,
            withAssumed(
                lim === null || lim === undefined
                    ? layout("notKnown")
                    : formatPower(lim, ""),
                s.export_limit_mw,
            ),
        );
        if (isOwnSite)
            addRow(
                onboarding("surplusQuestion"),
                onboarding(
                    `surplusOption.${lim === 0 ? "no" : lim === null ? "not_sure" : "yes"}`,
                ),
            );
        const st = storage.present;
        const og = other.present;
        if (st !== null && og !== null)
            addRow(
                onboarding("equipmentLabel"),
                !st && !og
                    ? onboarding("equipmentNoneSummary")
                    : onboarding(
                          `equipmentOption.${st && og ? "both" : st ? "storage" : "other_generation"}`,
                      ),
            );
    }
    if (params) {
        addRow(
            config("measurementPoint"),
            withAssumed(
                config(
                    params.measurement_basis === "ac_generation"
                        ? "acGeneration"
                        : "netExport",
                ),
                plant.parameters_revision === 1 && currentRegime
                    ? "assumed"
                    : undefined,
            ),
        );
        addRow(
            config("productionStart"),
            format.longDay(params.production_start),
        );
    }
    if (currentRegime) {
        const { seller, seller_other: so, field_sources: rs } = currentRegime;
        const licenceCard = isLicensed
            ? "licensed"
            : isOwnSite
              ? "unlicensed_own_site"
              : isAllGrid
                ? "unlicensed_all_grid"
                : null;
        addRow(
            onboarding("stepHeading.licence"),
            licenceCard
                ? onboarding(`licenceCard.${licenceCard}`)
                : label("LicenceKind", currentRegime.licence_kind),
        );
        addRow(
            onboarding("assumedSellerLabel"),
            withAssumed(
                `${label("SellerKind", seller)}${seller === "other" && so ? ` (${so})` : ""}`,
                rs.seller,
            ),
        );
    }

    const unknownExportLimitRefused =
        lim === null && reasons.includes("unsupported_export_limit");
    const missingItems: Array<
        readonly ["inverter_capacity" | "export_limit" | "market_code", string]
    > = [];
    if (isOwnSite && inv === null)
        missingItems.push(["inverter_capacity", invLabel]);
    if (lim === null && !unknownExportLimitRefused)
        missingItems.push(["export_limit", exportLimitLabel]);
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
    const openTechnical = () => openSettings();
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
    const settingsButton = (subject: string, add?: boolean) =>
        btn(
            onboarding(add ? "add" : "change"),
            openTechnical,
            "text-button",
            onboarding(add ? "addSubject" : "changeSubject", { subject }),
        );
    const noticeMount = arrays[0]?.mount ?? null;

    return (
        <div className="pending-plant-summary">
            {reasons.length === 0 && (
                <p className="fine review-footer">
                    {onboarding("reviewFooter")}
                </p>
            )}
            {reasons.length > 0 && (
                <Notice>
                    {reasons.map((item) => {
                        const text = formatForecastNotice(
                            resolveForecastNotice({
                                reason: item,
                                exportLimitMw: lim,
                                mount: noticeMount,
                                canWrite,
                                context: "registration",
                                licenceKind: lk ?? null,
                            }),
                            onboarding,
                            config,
                            locale,
                        );
                        if (!text) return null;
                        if (
                            item === "unsupported_export_limit" &&
                            lim === null &&
                            canManage
                        )
                            return (
                                <p key={item} className="review-notice-row">
                                    <span>{text}</span>
                                    {settingsButton(powerQuestionSubject, true)}
                                </p>
                            );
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
                    {reasons.length === 0 &&
                        codeStateKnown &&
                        !missingMarketCode && <p>{t("forecastsDoNotWait")}</p>}
                    {missingItems.length > 0 && (
                        <ul className="review-not-known-list">
                            {missingItems.map(([key, subject]) => (
                                <li key={key}>
                                    <span className="review-value-row">
                                        <span>
                                            {onboarding(`notKnown.${key}`)}
                                        </span>
                                        {settingsButton(
                                            subject,
                                            key === "market_code",
                                        )}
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
                        {btn(t("openTechnicalDetails"), openTechnical)}
                    </div>
                </section>
            )}
        </div>
    );
}
