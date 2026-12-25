import { useLocale, useTranslations } from "next-intl";
import { dayTotal } from "@/features/forecast/day-forecast";
import type { Site, Tenant } from "@/lib/api";
import { plantDay } from "@/lib/format/time";
import { ExportDownload } from "@/ui/export-download";
import type { TomorrowReads } from "./tomorrow";
import type { RunningSite } from "./tomorrow-sheet";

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
    const file = useTranslations("ExportFile.files");
    const locale = useLocale();
    const [first, ...others] = sites.filter(isRunning);
    const reads = [...tomorrow.values()];
    const pending = reads.some(({ data, error }) => !data && !error);
    const anyForecast = reads.some(
        ({ data }) => data && dayTotal(data).kind !== "none",
    );
    if (!first || !others.length || (!pending && !anyForecast)) return null;
    // Taken with the figures: a press just after midnight still saves the day the list shows.
    const date = plantDay(first.timezone, 1);
    return (
        <div className="button-group portfolio-file">
            <ExportDownload
                label={t("tomorrowAllPlants")}
                pending={pending}
                build={async () => {
                    const { tomorrowSheet } = await import("./tomorrow-sheet");
                    return tomorrowSheet(tenant, [first, ...others], tomorrow, {
                        date,
                        locale,
                        file: file("all_plants"),
                        provisional: t("tomorrowProvisional"),
                    });
                }}
            />
        </div>
    );
}
