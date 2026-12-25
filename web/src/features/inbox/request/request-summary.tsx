"use client";
import { useLocale, useTranslations } from "next-intl";
import {
    deviceZone,
    formatShortPlantTime,
    formatShortTime,
    formatShortZonedTime,
    zoneDiffersFrom,
    zoneLabel,
} from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import type { components } from "@/lib/schema";
import { useLabel } from "@/ui/vocabulary";

type Summary = components["schemas"]["ChangeRequestSummaryOutput"];

export function useRequestTitle() {
    const t = useTranslations("ChangeRequests");
    const label = useLabel();
    return (item: Summary) => {
        if (!item.incident_action) return label("ChangeRequestKind", item.kind);
        const name =
            item.incident_title ||
            (item.incident_kind && label("IncidentKind", item.incident_kind));
        return [t(item.incident_action), name].filter(Boolean).join(" · ");
    };
}

export function RequestByline({
    item,
    named,
}: {
    item: Summary;
    named: boolean;
}) {
    const t = useTranslations("ChangeRequests");
    const locale = useLocale();
    return (
        <p className="fine">
            {named && (
                <>
                    {item.proposed_by.name}
                    {item.former_member ? ` · ${t("formerMember")}` : ""}
                    {" · "}
                </>
            )}
            <time dateTime={item.created_at}>
                {formatShortTime(locale, item.created_at, deviceZone())}
            </time>
        </p>
    );
}

// The day is named once within one day, the zone once unless it changes between start and end.
function RequestPeriod({
    start,
    end,
    timezone,
}: {
    start: string;
    end: string;
    timezone: string;
}) {
    const locale = useLocale();
    const format = useFormat();
    const startAt = new Date(start);
    const zone = zoneLabel(timezone, startAt);
    const sameZone = zone === zoneLabel(timezone, new Date(end));
    const sameDay = format.date(start, timezone) === format.date(end, timezone);
    const formatMoment = sameZone ? formatShortTime : formatShortZonedTime;
    const formatClock = sameZone ? format.clock : format.zonedClock;
    return (
        <>
            <time dateTime={start}>
                {formatMoment(locale, start, timezone)}
            </time>
            {sameDay && sameZone ? "–" : " – "}
            <time dateTime={end}>
                {sameDay
                    ? formatClock(end, timezone)
                    : formatMoment(locale, end, timezone)}
            </time>
            {sameZone &&
                zoneDiffersFrom(timezone, deviceZone(), startAt) &&
                ` (${zone})`}
        </>
    );
}

export function RequestSummary({ item }: { item: Summary }) {
    const t = useTranslations("ChangeRequests");
    const locale = useLocale();
    return (
        <>
            <p>
                {item.period_end ? (
                    <RequestPeriod
                        start={item.period_start}
                        end={item.period_end}
                        timezone={item.timezone}
                    />
                ) : (
                    <>
                        <time dateTime={item.period_start}>
                            {formatShortPlantTime(
                                locale,
                                item.period_start,
                                item.timezone,
                            )}
                        </time>{" "}
                        – {t("ongoing")}
                    </>
                )}
                {item.kind === "production" &&
                    ` · ${t("intervals", { count: item.item_count })}`}
            </p>
            {item.decision_reason && (
                <p>{t("decisionReason", { reason: item.decision_reason })}</p>
            )}
        </>
    );
}
