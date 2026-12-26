import dynamic from "next/dynamic";
import { useTranslations } from "next-intl";
import { useState, type ComponentType } from "react";
import { sectionUnavailable } from "@/lib/on-demand";

export function PlantSectionLoading() {
    const t = useTranslations("PlantWorkspace");
    return <p role="status">{t("loadingSection")}</p>;
}

// A section whose code already arrived renders at once: React shows a suspended one's loading text for at least 300 ms.
export function onDemandSection<Props extends object>(
    load: () => Promise<ComponentType<Props>>,
) {
    let arrived: ComponentType<Props> | undefined;
    const fetchCode = () =>
        load().then((section) => (arrived = section), sectionUnavailable);
    const Awaited = dynamic(fetchCode);
    function Section(props: Props) {
        const [Shown] = useState<ComponentType<Props>>(
            () => arrived ?? Awaited,
        );
        return <Shown {...props} />;
    }
    // A chunk that failed once stays failed until a reload, so nothing is fetched ahead without a connection.
    const prepare = () => {
        if (navigator.onLine) fetchCode().catch(() => {});
    };
    return { Section, prepare };
}
