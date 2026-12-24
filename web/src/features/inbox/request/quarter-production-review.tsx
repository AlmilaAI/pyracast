"use client";
import { useTranslations } from "next-intl";
import { useId, useState } from "react";
import { MISSING } from "@/lib/format/number";
import { useFormat } from "@/lib/format/use-format";
import {
    distinctIntervals,
    groupByLocalHour,
    hourTotalMwh,
    mergedRevertOutcome,
    revertOutcome,
    type Bounds,
    type LocalHour,
} from "@/lib/production";
import type { DisplayUnits } from "@/ui/plant-units";
import { useGroupRemovalText, useRevertOutcomeText } from "@/ui/revert-outcome";
import {
    AutomaticIntervals,
    CapacityNotice,
    CurrentChangedNotice,
    currentChanged,
    exceedsCapacity,
    requestedReading,
    shownIntervals,
    useIntervalLabel,
    useReadingText,
    type ProductionItem,
    type Reading,
} from "./production-item";
import styles from "./quarter-review.module.css";

type HourProps = {
    hour: LocalHour;
    rows: readonly ProductionItem[];
    units: DisplayUnits;
    intervalLabel: (bounds: Bounds) => string;
};

function useEnergyChangeText(units: DisplayUnits) {
    const format = useFormat();
    return (from: number | null, to: number | null) => {
        if (to === null)
            return from === null
                ? MISSING
                : `${format.hourlyQuantity(from, units)} → ${MISSING}`;
        const before = from === null ? MISSING : format.hourly(from, units);
        return `${before} → ${format.hourlyQuantity(to, units)}`;
    };
}

function hourTotal(
    { startMs, endMs }: LocalHour,
    rows: readonly ProductionItem[],
    readingOf: (row: ProductionItem) => Reading | null,
) {
    return hourTotalMwh(
        startMs,
        endMs,
        rows.map((row) => {
            const reading = readingOf(row);
            return {
                starts_at: row.starts_at,
                ends_at: row.ends_at,
                energy_mwh: reading?.energy_mwh ?? null,
                quality: reading?.quality,
            };
        }),
    );
}

function coversHour(
    { startMs, endMs }: LocalHour,
    rows: readonly ProductionItem[],
) {
    let covered = startMs;
    for (const row of rows) {
        const end = Date.parse(row.ends_at);
        if (Date.parse(row.starts_at) !== covered || end <= covered)
            return false;
        covered = end;
    }
    return covered === endMs;
}

function RemovedHour({ hour, rows, units, intervalLabel }: HourProps) {
    const groupRemoval = useGroupRemovalText(units);
    const known = rows.flatMap((row) => row.revert_effective ?? []);
    const outcome = known.length
        ? mergedRevertOutcome(known, hour)
        : revertOutcome(null, hour, rows[0]?.proposed);
    return (
        <div className={styles.hourGroup}>
            <div className={styles.removalBody}>
                <p className={styles.removalLine}>
                    {groupRemoval.summary(
                        intervalLabel(hour),
                        rows.length,
                        outcome,
                        intervalLabel,
                    )}
                </p>
                <CurrentChangedNotice rows={rows} />
            </div>
        </div>
    );
}

function QuarterReview({
    row,
    units,
    intervalLabel,
}: {
    row: ProductionItem;
    units: DisplayUnits;
    intervalLabel: (bounds: Bounds) => string;
}) {
    const t = useTranslations("ChangeRequests");
    const text = useReadingText(units);
    const revertText = useRevertOutcomeText(units);
    const energyChange = useEnergyChangeText(units);
    const { current } = row;
    const requested = requestedReading(row);
    const details: string[] = [];
    if (row.action === "revert") {
        details.push(t("revert"));
        const outcome = revertOutcome(row.revert_effective, row, row.proposed);
        if (outcome) details.push(revertText(outcome, intervalLabel));
    }
    if (current && requested) {
        if (current.quality !== requested.quality)
            details.push(
                `${text.quality(current)} → ${text.quality(requested)}`,
            );
        if (text.source(current) !== text.source(requested))
            details.push(`${text.source(current)} → ${text.source(requested)}`);
    } else if (requested && requested.quality !== "valid")
        details.push(text.quality(requested));
    if (currentChanged(row)) details.push(text.atSubmission(row));
    return (
        <li className={styles.quarterRow}>
            <div className={styles.quarterMain}>
                <span className={styles.quarterTime}>{intervalLabel(row)}</span>
                <span className={styles.quarterValues}>
                    {energyChange(
                        current?.energy_mwh ?? null,
                        requested?.energy_mwh ?? null,
                    )}
                </span>
            </div>
            {details.length > 0 && (
                <p className={styles.quarterDiff}>{details.join(" · ")}</p>
            )}
            <CurrentChangedNotice rows={[row]} />
            <CapacityNotice row={row} />
        </li>
    );
}

function HourReview({
    hour,
    rows,
    units,
    intervalLabel,
    open,
    onToggle,
}: HourProps & { open: boolean; onToggle: () => void }) {
    const t = useTranslations("ChangeRequests");
    const panelId = useId();
    const energyChange = useEnergyChangeText(units);
    const currentTotal = hourTotal(hour, rows, (row) => row.current);
    const requestedTotal = hourTotal(hour, rows, requestedReading);
    const showTotal =
        coversHour(hour, rows) ||
        currentTotal !== null ||
        requestedTotal !== null;
    const automatic = distinctIntervals(
        rows.flatMap((row) => row.provider_intervals ?? []),
    );
    return (
        <div className={styles.hourGroup}>
            <button
                type="button"
                className={styles.hourToggle}
                aria-expanded={open}
                aria-controls={panelId}
                onClick={onToggle}
            >
                <span className={styles.hourHeading}>
                    <span className={styles.chevron} aria-hidden="true">
                        {open ? "▾" : "▸"}
                    </span>
                    <span>{intervalLabel(hour)}</span>
                </span>
                {showTotal && (
                    <span className={styles.hourTotal}>
                        {t("hourTotal")}:{" "}
                        <strong>
                            {energyChange(currentTotal, requestedTotal)}
                        </strong>
                    </span>
                )}
            </button>
            {open && (
                <div id={panelId}>
                    <ul className={styles.quarterList}>
                        {rows.map((row) => (
                            <QuarterReview
                                key={row.id}
                                row={row}
                                units={units}
                                intervalLabel={intervalLabel}
                            />
                        ))}
                    </ul>
                    {automatic.length > 0 && (
                        <div className={styles.hourMeta}>
                            <AutomaticIntervals
                                intervals={automatic}
                                units={units}
                                intervalLabel={intervalLabel}
                            />
                        </div>
                    )}
                </div>
            )}
        </div>
    );
}

export function QuarterProductionReview({
    items,
    units,
    timezone,
}: {
    items: readonly ProductionItem[];
    units: DisplayUnits;
    timezone: string;
}) {
    const [toggled, setToggled] = useState<ReadonlySet<string>>(
        () => new Set(),
    );
    const groups = groupByLocalHour(items, timezone);
    const intervalLabel = useIntervalLabel(timezone, [
        ...groups.map((group) => group.hour),
        ...items.flatMap(shownIntervals),
    ]);
    const toggle = (key: string) =>
        setToggled((current) => {
            const next = new Set(current);
            if (!next.delete(key)) next.add(key);
            return next;
        });
    return (
        <div className={styles.hourList}>
            {groups.map(({ key, hour, items: rows }) => {
                const shown = { hour, rows, units, intervalLabel };
                if (
                    rows.length >= 2 &&
                    rows.every((row) => row.action === "revert")
                )
                    return <RemovedHour key={key} {...shown} />;
                const exceeds = rows.some(exceedsCapacity);
                const toggleKey = `${key}:${exceeds}`;
                return (
                    <HourReview
                        key={key}
                        {...shown}
                        open={
                            (groups.length <= 2 || exceeds) !==
                            toggled.has(toggleKey)
                        }
                        onToggle={() => toggle(toggleKey)}
                    />
                );
            })}
        </div>
    );
}
