"use client";
import { useTranslations } from "next-intl";
import type { PlantScope } from "@/lib/api";
import { cadence, useApiList } from "@/lib/api/query";
import { plantDay } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { routes } from "@/lib/routes";
import type { components } from "@/lib/schema";
import { AppLink } from "@/ui/app-link";
import { Notice } from "@/ui/ui";
import { useCanManageWorkspace } from "@/ui/workspace-access";

type Stop = Pick<
    components["schemas"]["OutageCandidate"],
    "starts_at" | "ends_at" | "observed_through"
>;
type Hours = readonly { start: string; end: string }[];

const RECENT_DAYS = 7;

const isRecent = (stop: Stop, timezone: string) =>
    plantDay(timezone, 0, new Date(stop.observed_through)) >=
    plantDay(timezone, -RECENT_DAYS);

function overlaps(stop: Stop, hours: Hours) {
    const start = Date.parse(stop.starts_at);
    const end = Date.parse(stop.ends_at ?? stop.observed_through);
    return hours.some(
        (hour) => Date.parse(hour.start) < end && Date.parse(hour.end) > start,
    );
}

/** Points to the open question about a full stop, which Outages holds: one within `comparedHours`, else a recent one. */
export function StopNotice({
    scope,
    timezone,
    comparedHours,
}: {
    scope: PlantScope;
    timezone: string;
    comparedHours?: Hours;
}) {
    const t = useTranslations("OutageCandidates");
    const format = useFormat();
    const canAnswer = useCanManageWorkspace();
    const { data } = useApiList(
        "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/outage-candidates/",
        { path: scope },
        { poll: cadence.background },
    );
    const stop = data?.results.find(
        (row) =>
            row.kind === "full_stop" &&
            row.review_status === "pending" &&
            (comparedHours
                ? overlaps(row, comparedHours)
                : isRecent(row, timezone)),
    );
    if (!stop) return null;
    return (
        <Notice warning>
            {stop.ends_at
                ? t("stopNoticeEnded", {
                      period: format.period(
                          stop.starts_at,
                          stop.ends_at,
                          timezone,
                      ),
                  })
                : t("stopNotice", {
                      start: format.time(stop.starts_at, timezone),
                  })}{" "}
            {comparedHours && <>{t("stopNotCountedIfRecorded")} </>}
            <AppLink
                href={routes.plant(scope.tenant_id, scope.region_id, "outages")}
            >
                {t(canAnswer ? "answerInOutages" : "viewInOutages")}
            </AppLink>
        </Notice>
    );
}
