import { useLocale, useTranslations } from "next-intl";
import { dayTotal } from "@/features/forecast/day-forecast";
import type { Site, Tenant } from "@/lib/api";
import { useOffline } from "@/lib/connection";
import { plantDay } from "@/lib/format/time";
import { ExportDownload } from "@/ui/export-download";
import type { TomorrowReads } from "./tomorrow";
import type { RunningSite } from "./tomorrow-sheet";
import { isRecomputing, tomorrowReadState } from "./tomorrow-state";

// A suspended plant still produces, so its column stays and says that no forecast covers it.
const isRunning = (site: Site): site is RunningSite =>
    site.plant !== null &&
    (site.status === "approved" || site.status === "suspended");

export function TomorrowFile({
    tenant,
    sites,
    tomorrow,
}: {
    tenant: Pick<Tenant, "id" | "name">;
    sites: readonly Site[];
    tomorrow: TomorrowReads;
}) {
    const t = useTranslations("Dashboard");
    const forecast = useTranslations("Forecast");
    const file = useTranslations("ExportFile.files");
    const locale = useLocale();
    const offline = useOffline();
    const [first, ...others] = sites.filter(isRunning);
    const reads = [...tomorrow.values()];
    const waiting = reads.some(
        (read) => tomorrowReadState(read, offline) === "waiting",
    );
    const recomputing = reads.some((read) => isRecomputing(read, offline));
    const anyForecast = reads.some(
        ({ data }) => data && dayTotal(data).kind !== "none",
    );
    if (!first || !others.length || (!waiting && !anyForecast)) return null;
    // Taken with the figures: a press just after midnight still saves the day the list shows.
    const date = plantDay(first.timezone, 1);
    return (
        <div className="portfolio-file">
            <div className="button-group">
                <ExportDownload
                    label={t("tomorrowAllPlants")}
                    pending={waiting}
                    build={async () => {
                        const { tomorrowSheet } =
                            await import("./tomorrow-sheet");
                        return tomorrowSheet(
                            tenant,
                            [first, ...others],
                            tomorrow,
                            {
                                date,
                                locale,
                                file: file("all_plants"),
                                provisional: t("tomorrowProvisional"),
                                previous: t("tomorrowPrevious"),
                                offline,
                            },
                        );
                    }}
                />
            </div>
            {recomputing && (
                <p className="fine">{forecast("downloadWaitsForUpdate")}</p>
            )}
        </div>
    );
}
