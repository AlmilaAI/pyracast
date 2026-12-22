"use client";
import { useTranslations } from "next-intl";
import { Fragment, useId, type ReactNode, type RefObject } from "react";
import { PendingApproval } from "@/features/inbox/pending-approval";
import { useFormat } from "@/lib/format/use-format";
import { qualityOf } from "@/lib/production";
import type { Vocabulary } from "@/lib/vocabulary";
import { usePlantUnits } from "@/ui/plant-units";
import { ScrollRegion } from "@/ui/scroll-region";
import { useLabel } from "@/ui/vocabulary";
import {
    intervalKey,
    sameInterval,
    sourceMark,
    type Interval,
    type ProductionGroup,
    type SourceMark,
} from "./model";
import {
    ProductionReading,
    ProviderOriginal,
    providerOriginalKey,
    type ProviderOriginalReading,
} from "./production-reading";
import styles from "./production-table.module.css";

export function ProductionTable({
    tenantId,
    visibleGroups,
    openHours,
    onToggleHour,
    stagedKeys,
    officialReadings,
    dayMark,
    basis,
    time,
    intervalLabel,
    canManage,
    canAct,
    canSet,
    hasConfiguration,
    actionsDisabled,
    editingKey,
    editButtons,
    unavailable,
    onOpen,
    renderEditor,
}: {
    tenantId: number;
    visibleGroups: ProductionGroup[];
    openHours: ReadonlySet<string>;
    onToggleHour: (key: string) => void;
    stagedKeys: ReadonlySet<string>;
    officialReadings: boolean;
    // Said once for the day, so no row repeats it.
    dayMark: SourceMark | null;
    basis?: Vocabulary["MeasurementBasis"];
    time: (value: string) => string;
    intervalLabel: (bounds: Pick<Interval, "starts_at" | "ends_at">) => string;
    canManage: boolean;
    canAct: (row: Interval) => boolean;
    canSet: (row: Interval) => boolean;
    hasConfiguration: boolean;
    actionsDisabled: boolean;
    editingKey: string | undefined;
    editButtons: RefObject<Map<string, HTMLButtonElement>>;
    unavailable: (row: Interval) => string;
    onOpen: (row: Interval) => void;
    renderEditor: (row: Interval) => ReactNode;
}) {
    const t = useTranslations("ProductionHistory");
    const format = useFormat();
    const units = usePlantUnits();
    const label = useLabel();
    const tableId = useId();
    const tag = (text: string) => (
        <span className={styles.hourTag} key={text}>
            {text}
        </span>
    );

    const renderIntervalRow = (
        row: Interval,
        options?: {
            quarter?: boolean;
            rowId?: string;
            hideOriginals?: ReadonlySet<string>;
        },
    ) => {
        const key = intervalKey(row);
        const pending = row.pending_request_id;
        const held = pending != null;
        const act = canAct(row) && hasConfiguration;
        const notice = act || (held && !canManage) ? "" : unavailable(row);
        const interval = intervalLabel(row);
        const quality = row.effective?.quality;
        const state =
            quality && quality !== "valid"
                ? label("ObservationQuality", qualityOf(quality))
                : "";
        const mark = sourceMark(row, officialReadings);
        return (
            <Fragment key={key}>
                <tr
                    id={options?.rowId}
                    className={
                        options?.quarter
                            ? `production-quarter-row ${styles.quarterRow}`
                            : undefined
                    }
                >
                    <th
                        scope="row"
                        aria-label={
                            act ? `${interval} ${state}`.trim() : undefined
                        }
                    >
                        {act ? (
                            <button
                                ref={(button) => {
                                    if (button)
                                        editButtons.current.set(key, button);
                                    else editButtons.current.delete(key);
                                }}
                                className={styles.rowButton}
                                type="button"
                                disabled={actionsDisabled}
                                aria-label={t(
                                    canSet(row)
                                        ? "edit_interval"
                                        : "remove_correction_interval",
                                    { interval },
                                )}
                                onClick={() => onOpen(row)}
                            >
                                {interval}
                                <span aria-hidden="true"> ›</span>
                            </button>
                        ) : (
                            interval
                        )}
                        {state && <div className="fine">{state}</div>}
                    </th>
                    <td>
                        <ProductionReading
                            row={row}
                            mark={mark === dayMark ? null : mark}
                            basis={basis}
                            time={time}
                            hideOriginals={options?.hideOriginals}
                        />
                        {stagedKeys.has(key) && (
                            <div className={styles.hourTags}>
                                {tag(t("not_sent"))}
                            </div>
                        )}
                        {notice && <div className="fine">{notice}</div>}
                        {held && (
                            <PendingApproval
                                tenantId={tenantId}
                                requestId={pending}
                                subject={interval}
                            />
                        )}
                    </td>
                </tr>
                {editingKey === key && (
                    <tr>
                        <td className={styles.editorCell} colSpan={2}>
                            {renderEditor(row)}
                        </td>
                    </tr>
                )}
            </Fragment>
        );
    };

    return (
        <ScrollRegion label={t("production_intervals")}>
            <table className={`production-table ${styles.table}`}>
                <caption className="sr-only">
                    {t("production_intervals")}
                </caption>
                <thead>
                    <tr>
                        <th>{t("local_interval")}</th>
                        <th>{t("production_mwh", { unit: units.energy })}</th>
                    </tr>
                </thead>
                <tbody>
                    {visibleGroups.map((group, groupIndex) => {
                        if (group.kind === "interval")
                            return renderIntervalRow(group.row);
                        const open = openHours.has(group.key);
                        const rowIds = group.rows.map(
                            (_, rowIndex) =>
                                `${tableId}-h${groupIndex}-q${rowIndex}`,
                        );
                        const hourOriginals = new Map<
                            string,
                            ProviderOriginalReading
                        >();
                        for (const row of group.rows) {
                            const entered =
                                row.observation != null ||
                                row.effective?.aggregated === true;
                            if (!entered) continue;
                            const rowDuration =
                                Date.parse(row.ends_at) -
                                Date.parse(row.starts_at);
                            for (const original of row.provider_originals) {
                                const originalDuration =
                                    Date.parse(original.ends_at) -
                                    Date.parse(original.starts_at);
                                if (originalDuration <= rowDuration) continue;
                                const key = providerOriginalKey(original);
                                if (!hourOriginals.has(key))
                                    hourOriginals.set(key, original);
                            }
                        }
                        const hourOriginalKeys = new Set(hourOriginals.keys());
                        const states = [
                            (!group.complete || group.hasInvalid) &&
                                t("incomplete_hour"),
                            group.hasOutage && t("hour_outage"),
                            group.hasCurtailed &&
                                label("ObservationQuality", "curtailed"),
                        ].filter(Boolean);
                        const tags = [
                            group.hasProvisional &&
                                dayMark !== "provisional" &&
                                t("provisional"),
                            group.hasPending && t("pending_short"),
                            group.rows.some((row) =>
                                stagedKeys.has(intervalKey(row)),
                            ) && t("not_sent"),
                        ].filter((text) => text !== false);
                        return (
                            <Fragment key={group.key}>
                                <tr
                                    className={`production-hour-row ${styles.hourRow}`}
                                >
                                    <th scope="row">
                                        <button
                                            type="button"
                                            className={`production-hour-toggle ${styles.hourToggle}`}
                                            aria-expanded={open}
                                            aria-controls={rowIds.join(" ")}
                                            onClick={() =>
                                                onToggleHour(group.key)
                                            }
                                        >
                                            <span
                                                className={`production-hour-chevron ${styles.hourChevron}`}
                                                aria-hidden="true"
                                            >
                                                {open ? "▾" : "▸"}
                                            </span>
                                            <span>{intervalLabel(group)}</span>
                                        </button>
                                        {states.length > 0 && (
                                            <div className="fine">
                                                {states.join(" · ")}
                                            </div>
                                        )}
                                    </th>
                                    <td>
                                        <div className="production-value">
                                            {group.totalMwh != null
                                                ? format.hourly(
                                                      group.totalMwh,
                                                      units,
                                                  )
                                                : t("missing")}
                                        </div>
                                        {[...hourOriginals.values()].map(
                                            (original) => (
                                                <ProviderOriginal
                                                    key={providerOriginalKey(
                                                        original,
                                                    )}
                                                    original={original}
                                                    time={time}
                                                    showInterval={
                                                        !sameInterval(
                                                            original,
                                                            group,
                                                        )
                                                    }
                                                />
                                            ),
                                        )}
                                        {tags.length > 0 && (
                                            <div className={styles.hourTags}>
                                                {tags.map(tag)}
                                            </div>
                                        )}
                                    </td>
                                </tr>
                                {open &&
                                    group.rows.map((row, rowIndex) =>
                                        renderIntervalRow(row, {
                                            quarter: true,
                                            rowId: rowIds[rowIndex],
                                            hideOriginals: hourOriginalKeys,
                                        }),
                                    )}
                            </Fragment>
                        );
                    })}
                </tbody>
            </table>
        </ScrollRegion>
    );
}
