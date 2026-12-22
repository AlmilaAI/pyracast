"use client";
import { useTranslations } from "next-intl";
import type { PlantScope } from "@/lib/api";
import { cadence, useApiList } from "@/lib/api/query";
import { plantDay } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { routes } from "@/lib/routes";
import { AppLink } from "@/ui/app-link";
import { Notice } from "@/ui/ui";
import { useCanManageWorkspace } from "@/ui/workspace-access";

const RECENT_DAYS = 7;

/** Points from the forecast to the open question about a recent full stop; Outages holds it. */
export function StopNotice({
    scope,
    timezone,
}: {
    scope: PlantScope;
    timezone: string;
}) {
    const t = useTranslations("OutageCandidates");
    const format = useFormat();
    const canAnswer = useCanManageWorkspace();
    const { data } = useApiList(
        "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/outage-candidates/",
        { path: scope },
        { poll: cadence.background },
    );
    const earliest = plantDay(timezone, -RECENT_DAYS);
    const stop = data?.results.find(
        (row) =>
            row.kind === "full_stop" &&
            row.review_status === "pending" &&
            plantDay(timezone, 0, new Date(row.observed_through)) >= earliest,
    );
    if (!stop) return null;
    const start = format.time(stop.starts_at, timezone);
    return (
        <Notice>
            {stop.ends_at
                ? t("forecastNoticeEnded", {
                      start,
                      end: format.time(stop.ends_at, timezone),
                  })
                : t("forecastNotice", { start })}{" "}
            <AppLink
                href={routes.plant(scope.tenant_id, scope.region_id, "outages")}
            >
                {t(canAnswer ? "answerInOutages" : "viewInOutages")}
            </AppLink>
        </Notice>
    );
}
