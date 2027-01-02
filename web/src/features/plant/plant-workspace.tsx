"use client";
import { useTranslations } from "next-intl";
import dynamic from "next/dynamic";
import { Suspense, useEffect, useMemo, useRef, useState } from "react";
import type { Plant, PlantScope, Site } from "@/lib/api";
import { useApiQuery, useRefresh } from "@/lib/api/query";
import { useOffline } from "@/lib/connection";
import { plantDay, type PlantDays } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { replaceAddress, useNavigate } from "@/lib/leave-guard";
import { sectionUnavailable } from "@/lib/on-demand";
import {
    plantSections,
    plantView,
    routes,
    type PlantAddress,
    type PlantSection,
} from "@/lib/routes";
import { OwnPendingRequests } from "@/features/inbox/own-pending-requests";
import { useShownPlant } from "@/features/saved/saved-figures";
import { useWorkspace } from "@/features/workspace/workspace-shell";
import { inverterProblem, PlantDataNotice } from "@/ui/plant-link";
import { ViewNav } from "@/ui/action";
import { ExportPlant } from "@/ui/export-plant";
import { useAnnounce } from "@/ui/live-region";
import { usePageTitle } from "@/ui/page-title";
import { PlantUnits } from "@/ui/plant-units";
import { Notice } from "@/ui/ui";
import { StatusTag } from "@/ui/vocabulary";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";
import { consumeCreatedPlantArrival } from "@/features/portfolio/power-unit-memory";
import { onDemandSection, PlantSectionLoading } from "./on-demand-section";
import { sufficientFileRequest, takesFile } from "./forecast-notice";
import { ReviewNotice } from "./review-notice";
import { ShownDays } from "./shown-days";
import { ForecastSection } from "./workspace/forecast-section";
import {
    isErrorCostAvailable,
    isNeverApprovedPlant,
    isUnlicensedPlant,
    latestPlant,
} from "./latest-plant";
import { usePlantNavigation } from "./workspace/navigation";

const ProductionImport = dynamic(() =>
    import("@/features/production/production-import").then(
        (module) => module.ProductionImport,
        sectionUnavailable,
    ),
);
const PendingPlantSummary = dynamic(() =>
    import("./pending-plant-summary").then(
        (module) => module.PendingPlantSummary,
        sectionUnavailable,
    ),
);
const PlantExportDialog = dynamic(
    () =>
        import("./plant-export-dialog").then(
            (module) => module.PlantExportDialog,
            sectionUnavailable,
        ),
    { loading: () => null },
);
const onDemandSections = {
    outages: onDemandSection(() =>
        import("./outages").then((module) => module.Outages),
    ),
    production: onDemandSection(() =>
        import("./workspace/production-section").then(
            (module) => module.ProductionSection,
        ),
    ),
    settings: onDemandSection(() =>
        import("./workspace/settings-section").then(
            (module) => module.SettingsSection,
        ),
    ),
};
const Outages = onDemandSections.outages.Section;
const ProductionSection = onDemandSections.production.Section;
const SettingsSection = onDemandSections.settings.Section;

export function prepareSection(section: PlantSection) {
    if (section !== "forecast") onDemandSections[section].prepare();
}

function PlantConnectionNotice() {
    const t = useTranslations("PlantWorkspace");
    const offline = useOffline();
    return (
        <div
            className={offline ? "notice" : "sr-only"}
            aria-live="polite"
            role={offline ? "status" : undefined}
        >
            {offline && t("offline")}
        </div>
    );
}

function isApprovalLocation(tenantId: number, regionId: number) {
    return (
        window.location.pathname ===
            routes.plant(tenantId, regionId, "forecast") &&
        new URLSearchParams(window.location.search).get("from") === "approval"
    );
}

function ApprovalLanding({
    scope,
    forecastInterval,
    onComparison,
    onForecast,
}: {
    scope: PlantScope;
    forecastInterval: number;
    onComparison: () => void;
    onForecast: () => void;
}) {
    const settled = useRef(false);
    useEffect(() => prepareSection("production"), []);
    const resource = useApiQuery(
        "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/performance/",
        {
            path: scope,
            query: {
                start_date: undefined,
                end_date: undefined,
                gate: undefined,
            },
        },
        { cacheKey: [forecastInterval] },
    );
    useEffect(() => {
        if (settled.current || resource.loading) return;
        settled.current = true;
        if (!isApprovalLocation(scope.tenant_id, scope.region_id)) return;
        if (resource.data && resource.data.compared_intervals > 0)
            onComparison();
        else onForecast();
    }, [
        resource.loading,
        resource.data,
        scope.tenant_id,
        scope.region_id,
        onComparison,
        onForecast,
    ]);
    return <PlantSectionLoading />;
}

export function PlantWorkspace({
    plant,
    sitesUpdates,
    scope,
    timezone,
    region,
    section: tab,
    address,
    approvalLanding = false,
}: {
    plant: Plant;
    sitesUpdates: number;
    scope: PlantScope;
    timezone: string;
    region: Site;
    section: PlantSection;
    address: PlantAddress;
    approvalLanding?: boolean;
}) {
    const t = useTranslations("PlantWorkspace");
    const common = useTranslations("Common");
    const format = useFormat();
    const announce = useAnnounce();
    const headingRef = useRef<HTMLHeadingElement>(null);
    const exportButtonRef = useRef<HTMLButtonElement>(null);
    const [exportOpen, setExportOpen] = useState(false);
    const offline = useOffline();
    const { manage, propose, write } = useWorkspaceCapabilities();
    const { tenant, setActivePlant } = useWorkspace();
    const navigate = useNavigate();
    const refresh = useRefresh();
    const {
        show,
        replaceCurrent,
        navigationPending,
        leaving,
        navigating,
        selectTab,
        base,
        keep,
    } = usePlantNavigation(scope, tab, address);
    const [savedPlant, setSavedPlant] = useState<Plant>();
    const currentPlant = useMemo(
        () => latestPlant(plant, savedPlant),
        [plant, savedPlant],
    );
    if (savedPlant && currentPlant === plant) setSavedPlant(undefined);
    const {
        id: currentId,
        name: currentName,
        current_configuration: configuration,
    } = currentPlant;
    const { tenant_id: tenantId, region_id: regionId } = scope;
    const { status } = region;
    const { date } = address;
    const portfolio = routes.portfolio(tenantId);
    const changed = () => refresh.workspace(tenantId);
    const isPending = status === "pending";
    const neverApproved = isNeverApprovedPlant(status, currentPlant);
    const takesFileBeforeApproval =
        manage &&
        isPending &&
        currentPlant.parameters?.forecast_reasons.some(takesFile);
    const [comparisonDays, setComparisonDays] = useState<PlantDays>();
    const tomorrow = plantDay(timezone, 1);
    const forecastDate = date ?? tomorrow;
    const linked = !!region.link;
    const productionView = plantView("production", address);
    const unlicensed = isUnlicensedPlant(currentPlant);
    const fileRequest = sufficientFileRequest(
        currentPlant.parameters?.forecast_reasons ?? [],
        write,
    );
    const showMeteringChecklist = Boolean(
        unlicensed && fileRequest && !fileRequest.after_approval,
    );
    const errorCostAvailable = isErrorCostAvailable(timezone, currentPlant);
    const yesterday = plantDay(timezone, -1);
    const productionDay = date && date <= yesterday ? date : yesterday;
    const shownDays: PlantDays | undefined =
        tab === "forecast"
            ? [forecastDate, forecastDate]
            : tab !== "production" ||
                neverApproved ||
                (linked && productionView === "inverters")
              ? undefined
              : productionView === "comparison" ||
                  (productionView === "error-cost" && errorCostAvailable)
                ? comparisonDays
                : [productionDay, productionDay];
    const resolvingApproval =
        tab === "forecast" && approvalLanding && status === "approved";
    useEffect(() => {
        if (
            tab === "forecast" &&
            approvalLanding &&
            status !== "approved" &&
            isApprovalLocation(tenantId, regionId)
        )
            replaceAddress(
                routes.plant(tenantId, regionId, "forecast", address),
            );
    }, [tab, approvalLanding, status, tenantId, regionId, address]);
    usePageTitle(`${t(tab)} · ${currentName}`);
    const arrivalAnnouncement = isPending ? t("resubmitted") : common("saved");
    useEffect(() => {
        if (!consumeCreatedPlantArrival(tenantId, regionId, tab)) return;
        window.scrollTo(0, 0);
        headingRef.current?.focus({ preventScroll: true });
        announce(arrivalAnnouncement);
    }, [tenantId, regionId, tab, announce, arrivalAnnouncement]);
    useShownPlant({
        tenant: tenantId,
        site: regionId,
        plant: currentId,
        name: currentName,
        workspace: tenant.name,
    });
    useEffect(() => {
        setActivePlant((current) =>
            current?.siteId === regionId && current.plant === currentPlant
                ? current
                : { siteId: regionId, plant: currentPlant },
        );
    }, [setActivePlant, regionId, currentPlant]);
    useEffect(
        () => () =>
            setActivePlant((current) =>
                current?.siteId === regionId ? null : current,
            ),
        [setActivePlant, regionId],
    );
    return (
        <PlantUnits value={currentPlant.display_units}>
            <ExportPlant
                value={{
                    id: currentId,
                    tenantId,
                    workspaceName: tenant.name,
                    regionId,
                    name: currentName,
                    timezone,
                    displayUnits: currentPlant.display_units,
                    unlicensed,
                    canEditSales: manage && !region.edit_blocked_reason,
                    measurementBasis:
                        configuration?.measurement_basis ??
                        currentPlant.parameters?.measurement_basis,
                    needsUnlicensedFile: showMeteringChecklist,
                }}
            >
                <button
                    className="back-button"
                    onClick={() => navigate(portfolio)}
                >
                    {t("allPlants")}
                </button>
                {propose && (tab === "production" || tab === "outages") && (
                    <OwnPendingRequests
                        tenantId={tenantId}
                        plantId={currentId}
                    />
                )}
                <div className="page-heading plant-identity">
                    <div>
                        <h1 ref={headingRef} tabIndex={-1}>
                            {currentName}
                        </h1>
                    </div>
                    <div className="button-group">
                        {status !== "approved" && (
                            <StatusTag group="RegionStatus" value={status} />
                        )}
                        <button
                            ref={exportButtonRef}
                            type="button"
                            className={`button secondary${tab === "forecast" ? " forecast-tab-export-button" : ""}`}
                            disabled={offline}
                            onClick={() => setExportOpen(true)}
                        >
                            {t("exportData")}
                        </button>
                    </div>
                </div>
                {exportOpen && (
                    <PlantExportDialog
                        scope={scope}
                        timezone={timezone}
                        forecastInterval={
                            currentPlant.forecast_interval_minutes
                        }
                        onClose={() => {
                            setExportOpen(false);
                            exportButtonRef.current?.focus();
                        }}
                    />
                )}
                {format.zoneDiffers(timezone, shownDays) && (
                    <p className="fine plant-time">
                        {t("plantTime", {
                            zone: format.zone(timezone, shownDays),
                        })}
                    </p>
                )}
                <PlantConnectionNotice />
                <PlantDataNotice
                    tenant={tenant.id}
                    region={region}
                    onOutages={tab === "outages"}
                    onInverters={
                        tab === "production" && productionView === "inverters"
                    }
                />
                <ReviewNotice
                    region={region}
                    scope={scope}
                    correcting={
                        tab === "settings" &&
                        plantView("settings", address) === "configuration"
                    }
                />
                <ViewNav
                    tabs
                    label={t("plantSections")}
                    busy={navigating}
                    views={plantSections.map((section) => [
                        section,
                        t(section),
                    ])}
                    current={tab}
                    onSelect={selectTab}
                    onApproach={prepareSection}
                />
                <ShownDays value={setComparisonDays}>
                    <Suspense fallback={<PlantSectionLoading />}>
                        {tab === "forecast" ? (
                            neverApproved ? (
                                <PendingPlantSummary
                                    plant={currentPlant}
                                    region={region}
                                    scope={scope}
                                />
                            ) : resolvingApproval ? (
                                <ApprovalLanding
                                    scope={scope}
                                    forecastInterval={
                                        currentPlant.forecast_interval_minutes
                                    }
                                    onComparison={() =>
                                        replaceAddress(
                                            routes.plant(
                                                tenantId,
                                                regionId,
                                                "production",
                                                { view: "comparison" },
                                            ),
                                        )
                                    }
                                    onForecast={() =>
                                        replaceAddress(
                                            routes.plant(
                                                tenantId,
                                                regionId,
                                                "forecast",
                                                address,
                                            ),
                                        )
                                    }
                                />
                            ) : (
                                <ForecastSection
                                    onChanged={changed}
                                    onOpenExport={() => setExportOpen(true)}
                                    scope={scope}
                                    timezone={timezone}
                                    configurationId={configuration?.id}
                                    forecastInterval={
                                        currentPlant.forecast_interval_minutes
                                    }
                                    productionFromFiles={
                                        configuration !== null &&
                                        !currentPlant.readings_unavailable &&
                                        (configuration.measurement_basis ===
                                            "ac_generation" ||
                                            currentPlant.market_code === null)
                                    }
                                    date={forecastDate}
                                    baseDay={base.date || tomorrow}
                                    forecast={address.forecast}
                                    show={show}
                                    replaceCurrent={replaceCurrent}
                                    navigationPending={navigationPending}
                                />
                            )
                        ) : tab === "outages" ? (
                            <Outages
                                inverterProblem={inverterProblem(region.link)}
                                configuration={configuration}
                                capacity={currentPlant.capacity}
                                scope={scope}
                                timezone={timezone}
                                onChanged={changed}
                            />
                        ) : tab === "settings" ? (
                            <SettingsSection
                                plant={currentPlant}
                                sitesUpdates={sitesUpdates}
                                scope={scope}
                                region={region}
                                timezone={timezone}
                                view={plantView("settings", address)}
                                leaving={leaving("settings")}
                                show={show}
                                onSaved={(saved) =>
                                    setSavedPlant((previous) =>
                                        latestPlant(saved, previous),
                                    )
                                }
                                onChanged={changed}
                                onDeleted={async () => {
                                    await changed();
                                    navigate(portfolio);
                                }}
                            />
                        ) : neverApproved ? (
                            takesFileBeforeApproval ? (
                                <ProductionImport
                                    scope={scope}
                                    current
                                    awaitsApproval
                                    primaryUpload
                                    editing={false}
                                    onChanged={() => void changed()}
                                />
                            ) : (
                                <Notice>
                                    {t(
                                        manage &&
                                            isPending &&
                                            currentPlant.readings_unavailable
                                            ? "productionNotReadable"
                                            : "productionAfterApproval",
                                    )}
                                </Notice>
                            )
                        ) : (
                            <ProductionSection
                                link={region.link}
                                scope={scope}
                                timezone={timezone}
                                configurationId={configuration?.id}
                                forecastInterval={
                                    currentPlant.forecast_interval_minutes
                                }
                                basis={configuration?.measurement_basis}
                                marketReadings={
                                    currentPlant.market_code !== null &&
                                    configuration?.measurement_basis ===
                                        "net_export"
                                }
                                errorCostAvailable={errorCostAvailable}
                                view={productionView}
                                address={address}
                                baseDay={base.date}
                                leaving={leaving("production")}
                                show={show}
                                keep={keep}
                                replaceCurrent={replaceCurrent}
                                navigationPending={navigationPending}
                                onSaved={changed}
                            />
                        )}
                    </Suspense>
                </ShownDays>
            </ExportPlant>
        </PlantUnits>
    );
}
