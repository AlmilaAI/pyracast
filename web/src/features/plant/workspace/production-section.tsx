"use client";
import { useTranslations } from "next-intl";
import dynamic from "next/dynamic";
import { useState } from "react";
import type { PlantScope } from "@/lib/api";
import { reloadForNewRelease } from "@/lib/on-demand";
import { plantViews, type PlantAddress, type PlantView } from "@/lib/routes";
import type { Vocabulary } from "@/lib/vocabulary";
import {
    ProductionHistory,
    type ShownDay,
} from "@/features/production/production-history";
import { ViewNav } from "@/ui/action";
import { Notice } from "@/ui/ui";
import { PlantSectionLoading } from "../on-demand-section";

const ForecastPerformance = dynamic(
    () =>
        import("@/features/forecast/forecast-performance").then(
            (module) => module.ForecastPerformance,
            reloadForNewRelease(),
        ),
    { loading: PlantSectionLoading },
);

export function ProductionSection({
    scope,
    timezone,
    configurationId,
    forecastInterval,
    basis,
    marketReadings,
    view,
    address,
    baseDay,
    leaving,
    show,
    replaceCurrent,
    navigationPending,
    keep,
    onSaved,
}: {
    scope: PlantScope;
    timezone: string;
    configurationId: number | undefined;
    forecastInterval: number;
    basis: Vocabulary["MeasurementBasis"] | undefined;
    marketReadings: boolean;
    view: PlantView<"production">;
    address: PlantAddress;
    baseDay: string | undefined;
    leaving: boolean;
    show: (next: PlantAddress) => void;
    replaceCurrent: (next: PlantAddress) => boolean;
    navigationPending: boolean;
    keep: (next: PlantAddress) => void;
    onSaved: () => Promise<unknown>;
}) {
    const t = useTranslations("PlantWorkspace");
    const day = address.date;
    const [history, setHistory] = useState<ShownDay | null>(null);
    const [shown, setShown] = useState({ configurationId, view, day });
    const [discarded, setDiscarded] = useState<string | null>(null);
    if (
        shown.configurationId !== configurationId ||
        shown.view !== view ||
        shown.day !== day
    ) {
        setShown({ configurationId, view, day });
        setDiscarded(
            shown.configurationId !== configurationId && history?.unsent
                ? history.date
                : null,
        );
    }
    return (
        <>
            <ViewNav
                label={t("productionViews")}
                views={plantViews.production.map((name) => [name, t(name)])}
                current={view}
                onSelect={(next) => show({ view: next })}
            />
            {discarded !== null && discarded === history?.date && (
                <Notice>{t("configurationChanged")}</Notice>
            )}
            <fieldset
                disabled={leaving}
                inert={leaving}
                aria-busy={leaving || undefined}
            >
                {view === "comparison" ? (
                    <ForecastPerformance
                        key={configurationId}
                        scope={scope}
                        timezone={timezone}
                        forecastInterval={forecastInterval}
                        address={address}
                        show={show}
                        replaceCurrent={replaceCurrent}
                        navigationPending={navigationPending}
                        keep={keep}
                    />
                ) : (
                    <ProductionHistory
                        key={`history-${configurationId}`}
                        scope={scope}
                        configuration={configurationId}
                        basis={basis}
                        marketReadings={marketReadings}
                        timezone={timezone}
                        day={day}
                        baseDay={baseDay}
                        onDay={(next) => show({ date: next })}
                        onKeepDay={(next) => keep({ date: next })}
                        onShown={setHistory}
                        onSaved={onSaved}
                    />
                )}
            </fieldset>
        </>
    );
}
