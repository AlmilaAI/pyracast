"use client";
import { useTranslations } from "next-intl";
import { useEffect, useId, useRef } from "react";
import { BinEntry } from "@/features/trash/bin";
import type { Submission } from "@/lib/leave-guard";
import type { components } from "@/lib/schema";
import { Notice } from "@/ui/ui";

type BinnedPlant = {
    row: components["schemas"]["TrashedRegionOutput"];
    others: number;
    label: string;
};

export type BinOffer =
    | ({ kind: "offered" } & BinnedPlant)
    | ({ kind: "restoring"; submission: Submission } & BinnedPlant)
    | ({ kind: "failed"; message: string } & BinnedPlant);

export function BinnedPlantOffer({
    offer,
    onRestore,
    onAddNew,
}: {
    offer: BinOffer;
    onRestore: () => void;
    onAddNew: () => void;
}) {
    const t = useTranslations("PlantOnboarding");
    const bin = useTranslations("RecycleBin");
    const offerHeadingId = useId();
    const deadlineId = useId();
    const restoreButton = useRef<HTMLButtonElement>(null);
    useEffect(() => {
        if (offer.kind !== "restoring") restoreButton.current?.focus();
    }, [offer.kind]);
    return (
        <div role="group" aria-labelledby={offerHeadingId} className="notice">
            <BinEntry
                plant={offer.label}
                deadline={offer.row.purge_after}
                headingId={offerHeadingId}
                deadlineId={deadlineId}
            />
            {!offer.row.restore_blocker && <p>{bin("restoreHelp")}</p>}
            {offer.others > 0 && <p>{t("inBinMore")}</p>}
            {offer.kind === "failed" && (
                <Notice error focus={!!offer.row.restore_blocker}>
                    {offer.row.restore_blocker
                        ? bin(`blockers.${offer.row.restore_blocker}`)
                        : offer.message}
                </Notice>
            )}
            <div className="button-group">
                {!offer.row.restore_blocker && (
                    <button
                        ref={restoreButton}
                        aria-label={
                            offer.kind === "restoring"
                                ? undefined
                                : bin("restore", { name: offer.label })
                        }
                        aria-describedby={deadlineId}
                        type="button"
                        className="button"
                        disabled={offer.kind === "restoring"}
                        onClick={onRestore}
                    >
                        {offer.kind === "restoring"
                            ? bin("restoring")
                            : bin("restoreAction")}
                    </button>
                )}
                {offer.row.restore_blocker !== "location_already_exists" && (
                    <button
                        type="button"
                        className="button secondary"
                        disabled={offer.kind === "restoring"}
                        onClick={onAddNew}
                    >
                        {t("addNewPlant")}
                    </button>
                )}
            </div>
        </div>
    );
}
