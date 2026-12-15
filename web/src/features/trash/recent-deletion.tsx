"use client";
import { useTranslations } from "next-intl";
import {
    createContext,
    useContext,
    useEffect,
    useState,
    type ReactNode,
} from "react";
import { BinEntry, useTrash } from "./bin";
import { api } from "@/lib/api/client";
import { useRefresh } from "@/lib/api/query";
import { AsyncButton } from "@/ui/form";

type Plant = { tenant: number; region: number; name: string };
type Outcome =
    | { kind: "none" }
    | ({ kind: "deleted" } & Plant)
    | ({ kind: "restored" } & Plant);
type Recent = { outcome: Outcome; set: (outcome: Outcome) => void };

const RecentDeletion = createContext<Recent>({
    outcome: { kind: "none" },
    set: () => {},
});

// Forgets the outcome once the person leaves the workspace it happened in.
export function RecentDeletionProvider({
    tenant,
    children,
}: {
    tenant: number | undefined;
    children: ReactNode;
}) {
    const [outcome, set] = useState<Outcome>({ kind: "none" });
    const [shown, setShown] = useState(tenant);
    if (shown !== tenant) {
        setShown(tenant);
        set({ kind: "none" });
    }
    return <RecentDeletion value={{ outcome, set }}>{children}</RecentDeletion>;
}

export function useRememberDeletion() {
    const { set } = useContext(RecentDeletion);
    return (plant: Plant) => set({ kind: "deleted", ...plant });
}

// A plant restored from the bin no longer offers its undo.
export function useForgetDeletion() {
    const { outcome, set } = useContext(RecentDeletion);
    return (region: number) => {
        if (outcome.kind !== "none" && outcome.region === region)
            set({ kind: "none" });
    };
}

// Stays until the person undoes or dismisses it, so a deletion can be taken back from the list.
export function DeletedNotice({ tenant }: { tenant: number }) {
    const t = useTranslations("RecycleBin");
    const refresh = useRefresh();
    const { outcome, set } = useContext(RecentDeletion);
    const deleted = outcome.kind === "deleted" && outcome.tenant === tenant;
    const { regions: trash, workspace, plantLabel } = useTrash(tenant, deleted);
    const rows = trash.data?.results;
    const row = deleted
        ? rows?.find((item) => item.id === outcome.region)
        : undefined;
    const gone = deleted && trash.answered && !!rows && !trash.error && !row;
    useEffect(() => {
        if (gone) set({ kind: "none" });
    }, [gone, set]);
    if (outcome.kind === "none" || outcome.tenant !== tenant || gone)
        return null;
    const plant = plantLabel(
        rows ?? [],
        row ?? { id: outcome.region, plant_name: outcome.name },
    );
    const dismiss = (
        <button
            className="text-button"
            type="button"
            onClick={() => set({ kind: "none" })}
        >
            {t("dismiss")}
        </button>
    );
    if (outcome.kind === "restored")
        return (
            <div className="notice" style={{ overflowWrap: "anywhere" }}>
                <p role="status">{t("restored", { plant, workspace })}</p>
                {dismiss}
            </div>
        );
    // The status holds only the sentence, so the Undo button's failure alert is not inside it.
    return (
        <div className="notice" style={{ overflowWrap: "anywhere" }}>
            <BinEntry
                plant={plant}
                workspace={workspace}
                deadline={row?.purge_after}
            />
            {row?.restore_blocker && (
                <p role="alert">{t(`blockers.${row.restore_blocker}`)}</p>
            )}
            {trash.error && <p role="alert">{trash.error}</p>}
            <div className="button-group">
                <AsyncButton
                    key={row?.restore_blocker ?? "undo"}
                    variant="secondary"
                    disabled={!row || !!row.restore_blocker || !!trash.error}
                    onClick={async () => {
                        try {
                            await api.post(
                                "/api/tenants/{tenant_id}/regions/{region_id}/restore/",
                                {
                                    path: {
                                        tenant_id: tenant,
                                        region_id: outcome.region,
                                    },
                                },
                            );
                            set({ ...outcome, kind: "restored", name: plant });
                        } finally {
                            await refresh.workspace(tenant);
                        }
                    }}
                >
                    {t("undo")}
                </AsyncButton>
                {dismiss}
            </div>
        </div>
    );
}
