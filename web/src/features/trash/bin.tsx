import { useTranslations } from "next-intl";
import { useWorkspace } from "@/features/workspace/workspace-shell";
import { type Binned, binLabel, namedWithId } from "@/lib/identity";
import { cadence, useApiList } from "@/lib/api/query";
import { useFormat } from "@/lib/format/use-format";

export function useTrash(tenant: number, enabled = true, poll = true) {
    const column = useTranslations("CsvFile.columns");
    const { tenant: current } = useWorkspace();
    const regions = useApiList(
        "/api/tenants/{tenant_id}/trash/regions/",
        { path: { tenant_id: tenant } },
        { enabled, poll: poll && cadence.steady },
    );
    return {
        regions,
        workspace: namedWithId(current.name, current.id, column("workspace")),
        plantLabel: (rows: readonly Binned[], row: Binned) =>
            binLabel(rows, row, column("plant")),
    };
}

export function BinEntry({
    plant,
    workspace,
    deadline,
    headingId,
    deadlineId,
}: {
    plant: string;
    workspace: string;
    deadline?: string;
    headingId?: string;
    deadlineId?: string;
}) {
    const t = useTranslations("RecycleBin");
    const format = useFormat();
    const title = t("movedToBin", { plant, workspace });
    return (
        <>
            <p
                id={headingId}
                role={headingId ? undefined : "status"}
                style={{ overflowWrap: "anywhere" }}
            >
                {headingId ? <strong>{title}</strong> : title}
            </p>
            {deadline && (
                <p id={deadlineId}>
                    {t("permanentDeletion")}:{" "}
                    <time dateTime={deadline}>
                        {format.deviceTime(deadline)}
                    </time>
                </p>
            )}
        </>
    );
}
