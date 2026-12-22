import { useTranslations } from "next-intl";
import { useWorkspace } from "@/features/workspace/workspace-shell";
import { namedWithId } from "@/lib/identity";

export function DecisionTarget({
    name,
    region,
}: {
    name: string;
    region: number;
}) {
    const { tenant } = useWorkspace();
    const t = useTranslations("ExportFile.columns");
    return (
        <p style={{ overflowWrap: "anywhere" }}>
            {t("workspace")}:{" "}
            <bdi>{namedWithId(tenant.name, tenant.id, t("workspace"))}</bdi>
            <br />
            {t("plant")}: <bdi>{namedWithId(name, region, t("plant"))}</bdi>
        </p>
    );
}
