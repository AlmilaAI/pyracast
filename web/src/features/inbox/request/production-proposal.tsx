"use client";
import { useLocale, useTranslations } from "next-intl";
import {
    formatShortPlantTime,
    formatShortZonedTime,
    zoneLabel,
} from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { intervalKey, revertOutcome } from "@/lib/production";
import type { DisplayUnits } from "@/ui/plant-units";
import { useRevertOutcomeText } from "@/ui/revert-outcome";
import {
    AutomaticIntervals,
    CapacityNotice,
    CurrentChangedNotice,
    requestedReading,
    restoredIntervals,
    restoredReading,
    shownIntervals,
    useIntervalLabel,
    useReadingText,
    type ProductionItem,
    type Reading,
} from "./production-item";

function ReadingValue({
    value,
    units,
}: {
    value: Reading | null;
    units: DisplayUnits;
}) {
    const t = useTranslations("ChangeRequests");
    const format = useFormat();
    const text = useReadingText(units);
    return value ? (
        <>
            <p className="proposal-energy">
                {format.hourlyQuantity(value.energy_mwh, units)}
            </p>
            <p>
                {text.quality(value)} · {text.source(value)}
            </p>
        </>
    ) : (
        <p>{t("noReading")}</p>
    );
}

export function ProductionProposal({
    heading: Heading,
    row,
    units,
    timezone,
    closed,
}: {
    heading: "h3" | "h4";
    row: ProductionItem;
    units: DisplayUnits;
    timezone: string;
    closed: boolean;
}) {
    const t = useTranslations("ChangeRequests");
    const locale = useLocale();
    const format = useFormat();
    const text = useReadingText(units);
    const revertText = useRevertOutcomeText(units);
    const intervalLabel = useIntervalLabel(timezone, shownIntervals(row));
    const ValueHeading = Heading === "h3" ? "h4" : "h5";
    const plantTime = (value: string) =>
        formatShortPlantTime(locale, value, timezone);
    const zoneChanges =
        zoneLabel(timezone, new Date(row.starts_at)) !==
        zoneLabel(timezone, new Date(row.ends_at));
    const outcome =
        row.action === "revert"
            ? revertOutcome(row.revert_effective, row, row.proposed)
            : null;
    const restored = restoredIntervals(row);
    return (
        <section className="proposal-comparison">
            <Heading>
                {zoneChanges
                    ? `${formatShortZonedTime(locale, row.starts_at, timezone)} – ${format.zonedClock(row.ends_at, timezone)}`
                    : `${plantTime(row.starts_at)} – ${format.plantClock(row.ends_at, timezone)}`}
            </Heading>
            {row.action === "revert" && <p>{t("revert")}</p>}
            {outcome && (
                <p className="fine">{revertText(outcome, intervalLabel)}</p>
            )}
            <div className="proposal-values">
                <div>
                    <ValueHeading>
                        {t(closed ? "atDecision" : "current")}
                    </ValueHeading>
                    <ReadingValue value={row.current} units={units} />
                </div>
                <div>
                    <ValueHeading>{t("proposed")}</ValueHeading>
                    {restored.length > 0 ? (
                        restored.map((interval) => (
                            <div key={intervalKey(interval)}>
                                <p className="fine">
                                    {intervalLabel(interval)}
                                </p>
                                <ReadingValue
                                    value={restoredReading(interval)}
                                    units={units}
                                />
                            </div>
                        ))
                    ) : (
                        <ReadingValue
                            value={requestedReading(row)}
                            units={units}
                        />
                    )}
                </div>
            </div>
            <p className="fine">{text.atSubmission(row)}</p>
            <CurrentChangedNotice rows={[row]} />
            <CapacityNotice row={row} />
            {!!row.provider_intervals?.length && (
                <AutomaticIntervals
                    intervals={row.provider_intervals}
                    units={units}
                    intervalLabel={({ starts_at, ends_at }) =>
                        `${plantTime(starts_at)} – ${plantTime(ends_at)}`
                    }
                />
            )}
        </section>
    );
}
