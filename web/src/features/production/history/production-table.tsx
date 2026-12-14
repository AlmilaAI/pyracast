"use client";
import { useTranslations } from "next-intl";
import { Fragment, type ReactNode, type RefObject } from "react";
import { PendingApproval } from "@/features/inbox/pending-approval";
import type { Vocabulary } from "@/lib/vocabulary";
import { usePlantUnits } from "@/ui/plant-units";
import { ScrollRegion } from "@/ui/scroll-region";
import { intervalKey, type Interval } from "./model";
import { ProductionReading } from "./production-reading";

export function ProductionTable({
    tenantId,
    visibleRows,
    basis,
    time,
    intervalLabel,
    canManage,
    canAct,
    hasConfiguration,
    actionsDisabled,
    editingKey,
    editButtons,
    unavailable,
    onOpen,
    renderEditor,
}: {
    tenantId: number;
    visibleRows: Interval[];
    basis?: Vocabulary["MeasurementBasis"];
    time: (value: string) => string;
    intervalLabel: (row: Interval) => string;
    canManage: boolean;
    canAct: (row: Interval) => boolean;
    hasConfiguration: boolean;
    actionsDisabled: boolean;
    editingKey: string | undefined;
    editButtons: RefObject<Map<string, HTMLButtonElement>>;
    unavailable: (row: Interval) => string;
    onOpen: (row: Interval) => void;
    renderEditor: (row: Interval) => ReactNode;
}) {
    const t = useTranslations("ProductionHistory");
    const units = usePlantUnits();
    const actions = visibleRows.some(
        (row) =>
            row.pending_request_id != null ||
            (hasConfiguration && canAct(row)) ||
            Boolean(unavailable(row)),
    );
    return (
        <ScrollRegion label={t("production_intervals")}>
            <table className="production-table">
                <caption>{t("production_intervals")}</caption>
                <thead>
                    <tr>
                        <th>{t("local_interval")}</th>
                        <th>{t("production_mwh", { unit: units.energy })}</th>
                        {actions && <th>{t("actions")}</th>}
                    </tr>
                </thead>
                <tbody>
                    {visibleRows.map((row) => {
                        const key = intervalKey(row);
                        const pending = row.pending_request_id;
                        const held = pending != null;
                        const act = canAct(row) && hasConfiguration;
                        const notice = act ? "" : unavailable(row);
                        return (
                            <Fragment key={key}>
                                <tr>
                                    <th scope="row">{intervalLabel(row)}</th>
                                    <td>
                                        <ProductionReading
                                            row={row}
                                            basis={basis}
                                            time={time}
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
                                                                editButtons.current.delete(
                                                                    key,
                                                                );
                                                        }}
                                                        className="button secondary"
                                                        type="button"
                                                        disabled={
                                                            actionsDisabled
                                                        }
                                                        aria-label={t(
                                                            "edit_interval",
                                                            {
                                                                interval:
                                                                    intervalLabel(
                                                                        row,
                                                                    ),
                                                            },
                                                        )}
                                                        onClick={() =>
                                                            onOpen(row)
                                                        }
                                                    >
                                                        {t("edit")}
                                                    </button>
                                                ) : (
                                                    notice && (
                                                        <span className="fine">
                                                            {notice}
                                                        </span>
                                                    )
                                                ))}
                                            {held && (
                                                <PendingApproval
                                                    tenantId={tenantId}
                                                    requestId={pending}
                                                    subject={intervalLabel(row)}
                                                />
                                            )}
                                        </td>
                                    )}
                                </tr>
                                {editingKey === key && (
                                    <tr>
                                        <td colSpan={actions ? 3 : 2}>
                                            {renderEditor(row)}
                                        </td>
                                    </tr>
                                )}
                            </Fragment>
                        );
                    })}
                </tbody>
            </table>
        </ScrollRegion>
    );
}
