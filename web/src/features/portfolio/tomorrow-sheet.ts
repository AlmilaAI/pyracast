import { forecastHours } from "@/features/forecast/day-forecast";
import type { Tenant } from "@/lib/api";
import { plantsForecastExport } from "@/lib/plants-forecast-export";
import { cleanLabel, namedWithId } from "@/lib/identity";
import { siteName } from "./portfolio-search";
import type { TomorrowSnapshot } from "./tomorrow-state";

export function tomorrowSheet(
    tenant: Pick<Tenant, "id" | "name">,
    snapshot: TomorrowSnapshot,
    labels: {
        file: string;
        provisional: (days: number) => string;
        previous: string;
        incomplete: string;
        none: string;
        unreadable: string;
        notice: string;
    },
) {
    const { locale, plants } = snapshot;
    const contributors = plants.filter(
        ({ kind }) => kind === "total" || kind === "incomplete",
    );
    const zones = new Set(contributors.map((item) => item.timezone));
    const dates = [...new Set(contributors.map((item) => item.date))].sort(
        (a, b) => a.localeCompare(b, locale),
    );
    const timezone = zones.size === 1 ? contributors[0]!.timezone : "UTC";

    const byName = new Intl.Collator(locale, { numeric: true });
    const names = plants.map(({ site }) => cleanLabel(siteName(site)));
    const counts = new Map<string, number>();
    const key = (name: string) => name.normalize().toLowerCase();
    for (const name of names)
        counts.set(key(name), (counts.get(key(name)) ?? 0) + 1);
    const periods = new Set(plants.map((plant) => plant.period.join("/")));
    const columns = plants
        .map((item, index) => {
            const { site, read, previous, provisionalRecordDays, kind } = item;
            const name = names[index]!;
            const label =
                counts.get(key(name))! > 1
                    ? namedWithId(name, site.id, "")
                    : name;
            return {
                ...item,
                label,
                name: [
                    label,
                    (periods.size > 1 || zones.size > 1) &&
                        `${item.date} ${item.timezone}`,
                    provisionalRecordDays !== null &&
                        labels.provisional(provisionalRecordDays),
                    previous && labels.previous,
                    kind !== "total" && kind !== "waiting" && labels[kind],
                ]
                    .filter(Boolean)
                    .join(" · "),
                displayUnits: site.plant.display_units,
                hours:
                    kind === "unreadable"
                        ? ("unreadable_forecast" as const)
                        : kind === "none" || !read?.data
                          ? ("no_forecast" as const)
                          : forecastHours(read.data, true, {
                                bounds: item.period,
                            }),
            };
        })
        .sort((a, b) => byName.compare(a.label, b.label));
    return {
        ...plantsForecastExport(
            { tenantId: tenant.id, workspaceName: tenant.name, timezone },
            dates,
            columns,
            labels.file,
        ),
        notice: labels.notice,
    };
}
