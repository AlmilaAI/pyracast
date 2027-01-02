import { useTranslations } from "next-intl";
import { Fragment, useRef } from "react";
import type { Tenant } from "@/lib/api";
import { ExportDownload } from "@/ui/export-download";
import { totalLimits, type TomorrowSnapshot } from "./tomorrow-state";

export function TomorrowFile({
    tenant,
    tomorrow,
    reveal,
}: {
    tenant: Pick<Tenant, "id" | "name">;
    tomorrow: TomorrowSnapshot;
    reveal: (id: number) => void;
}) {
    const t = useTranslations("Dashboard");
    const lastJump = useRef<number | null>(null);
    const forecast = useTranslations("Forecast");
    const file = useTranslations("ExportFile.files");
    const { plants, waiting, recomputing } = tomorrow;
    if (plants.length < 2) return null;
    const included = plants.filter(
        ({ kind }) => kind === "total" || kind === "incomplete",
    ).length;
    const parts: { text: string; ids?: number[] }[] = [];
    if (!waiting)
        parts.push({
            text: t("tomorrowScope", { included, total: plants.length }),
        });
    else if (plants.some(({ read }) => read?.retrying))
        parts.push({ text: t("tomorrowReading") });
    for (const reason of [
        "previous",
        "incomplete",
        "none",
        "unreadable",
    ] as const) {
        const ids = plants
            .filter((item) =>
                reason === "previous" ? item.previous : item.kind === reason,
            )
            .map(({ site }) => site.id);
        if (ids.length)
            parts.push({
                text: t(`tomorrowExceptions.${reason}`, { count: ids.length }),
                ids,
            });
    }
    if (!waiting && included)
        for (const limit of totalLimits(plants)) parts.push({ text: t(limit) });
    const labels = {
        notice: parts.map((part) => part.text).join(" · "),
        file: file("all_plants"),
        previous: t("tomorrowPrevious"),
        provisional: (days: number) => t("tomorrowProvisional", { days }),
        incomplete: t("fileIncomplete"),
        none: t("fileNone"),
        unreadable: t("fileUnreadable"),
    };
    return (
        <div className="portfolio-file">
            {parts.length > 0 && (
                <p className="fine">
                    {parts.map(({ text, ids }, i) => (
                        <Fragment key={text}>
                            {i > 0 && " · "}
                            {ids ? (
                                <button
                                    type="button"
                                    className="tomorrow-jump"
                                    onClick={() => {
                                        const last = lastJump.current;
                                        const index =
                                            last === null
                                                ? -1
                                                : ids.indexOf(last);
                                        const id =
                                            ids[(index + 1) % ids.length]!;
                                        lastJump.current = id;
                                        reveal(id);
                                    }}
                                >
                                    {text}
                                </button>
                            ) : (
                                text
                            )}
                        </Fragment>
                    ))}
                </p>
            )}
            {(waiting || included > 0) && (
                <div className="button-group">
                    <ExportDownload
                        label={t("tomorrowAllPlants")}
                        pending={waiting}
                        build={async () => {
                            const { tomorrowSheet } =
                                await import("./tomorrow-sheet");
                            return tomorrowSheet(tenant, tomorrow, labels);
                        }}
                    />
                </div>
            )}
            {recomputing && (
                <p className="fine">{forecast("downloadWaitsForUpdate")}</p>
            )}
        </div>
    );
}
