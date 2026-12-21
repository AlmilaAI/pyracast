"use client";
import { useTranslations } from "next-intl";
import { Fragment, useId, type ReactNode, type RefObject } from "react";
import { PendingApproval } from "@/features/inbox/pending-approval";
import { useFormat } from "@/lib/format/use-format";
import type { Vocabulary } from "@/lib/vocabulary";
import { usePlantUnits } from "@/ui/plant-units";
import { ScrollRegion } from "@/ui/scroll-region";
import { useLabel } from "@/ui/vocabulary";
import {
    intervalKey,
    sameInterval,
    type Interval,
    type ProductionGroup,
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
    const allRows = visibleGroups.flatMap((group) =>
        group.kind === "interval" ? [group.row] : group.rows,
    );
    const actions = allRows.some(
        (row) =>
            row.pending_request_id != null ||
            (hasConfiguration && canAct(row)) ||
            Boolean(unavailable(row)),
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
        const revertOnly = act && !canSet(row);
        const notice = act ? "" : unavailable(row);
        const interval = intervalLabel(row);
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
                    <th scope="row">{interval}</th>
                    <td>
                        <ProductionReading
                            row={row}
                            basis={basis}
                            time={time}
                            hideOriginals={options?.hideOriginals}
                        />
                    </td>
                    {actions && (
                        <td>
                            {(canManage || !held) &&
                                (act ? (
                                    <button
                                        ref={(button) => {
                                            if (button)
                                                editButtons.current.set(
                                                    key,
                                                    button,
                                                );
                                            else
                                                editButtons.current.delete(key);
                                        }}
                                        className="button secondary"
                                        type="button"
                                        disabled={actionsDisabled}
                                        aria-label={t(
                                            revertOnly
                                                ? "remove_correction_interval"
                                                : "edit_interval",
                                            { interval },
                                        )}
                                        onClick={() => onOpen(row)}
                                    >
                                        {t(
                                            revertOnly
                                                ? "remove_correction"
                                                : "edit",
                                        )}
                                    </button>
                                ) : (
                                    notice && (
                                        <span className="fine">{notice}</span>
                                    )
                                ))}
                            {held && (
                                <PendingApproval
                                    tenantId={tenantId}
                                    requestId={pending}
                                    subject={interval}
                                />
                            )}
                        </td>
                    )}
                </tr>
                {editingKey === key && (
                    <tr>
                        <td colSpan={actions ? 3 : 2}>{renderEditor(row)}</td>
                    </tr>
                )}
            </Fragment>
        );
    };

    return (
        <ScrollRegion label={t("production_intervals")}>
            <table className="production-table">
                <caption className="sr-only">
                    {t("production_intervals")}
                </caption>
                <thead>
                    <tr>
                        <th>{t("local_interval")}</th>
                        <th>{t("production_mwh", { unit: units.energy })}</th>
                        {actions && (
                            <th>
                                <span className="sr-only">{t("actions")}</span>
                            </th>
                        )}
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
                        const stagedCount = group.rows.filter((r) =>
                            stagedKeys.has(intervalKey(r)),
                        ).length;
                        const tags = [
                            (!group.complete || group.hasInvalid) &&
                                t("incomplete_hour"),
                            group.hasOutage && t("hour_outage"),
                            group.hasCurtailed &&
                                label("ObservationQuality", "curtailed"),
                            group.hasProvisional && t("provisional"),
                        ].filter((tag): tag is string => Boolean(tag));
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
                                                {tags.map((tag) => (
                                                    <span
                                                        className={
                                                            styles.hourTag
                                                        }
                                                        key={tag}
                                                    >
                                                        {tag}
                                                    </span>
                                                ))}
                                            </div>
                                        )}
                                    </td>
                                    {actions && (
                                        <td>
                                            {(group.hasPending ||
                                                stagedCount > 0) && (
                                                <div
                                                    className={styles.hourTags}
                                                >
                                                    {group.hasPending && (
                                                        <span
                                                            className={
                                                                styles.hourTag
                                                            }
                                                        >
                                                            {t("pending_short")}
                                                        </span>
                                                    )}
                                                    {stagedCount > 0 && (
                                                        <span
                                                            className={
                                                                styles.hourTag
                                                            }
                                                        >
                                                            {t("staged_short", {
                                                                count: stagedCount,
                                                            })}
                                                        </span>
                                                    )}
                                                </div>
                                            )}
                                        </td>
                                    )}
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
