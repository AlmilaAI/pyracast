"use client";
import dynamic from "next/dynamic";
import { useState } from "react";
import type { Loaded } from "@/lib/api/query";
import { sectionUnavailable } from "@/lib/on-demand";
import type { components } from "@/lib/schema";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";
import type { LossProps } from "./open-loss-check";
import { partialReturnOpen } from "@/lib/outage-days";
import { openLossPlacement } from "./outage/loss-placement";

const ForecastCheck = dynamic(
    () =>
        import("./open-loss-check").then(
            (module) => module.OpenLossCheck,
            () => () => null,
        ),
    { loading: () => null },
);
const OutagesCheck = dynamic(
    () =>
        import("./open-loss-check").then(
            (module) => module.OpenLossCheck,
            sectionUnavailable,
        ),
    { loading: () => null },
);

export function LossQuestions({
    resource,
    ...props
}: Omit<LossProps, "items" | "resource"> & {
    resource: Loaded<components["schemas"]["IncidentPage"]>;
}) {
    const { manage: direct, propose } = useWorkspaceCapabilities();
    const hasCard = props.surface === "outages";
    const limit =
        propose &&
        resource.data?.proposal_unavailable_reason === "pending_request_limit";
    const items =
        resource.data?.results.filter((row) => {
            const { upper } = openLossPlacement(row, {
                propose,
                hasCard,
                timezone: props.timezone,
            });
            return (
                !!upper &&
                (upper.kind === "waiting_return" ||
                    direct ||
                    !!upper.link ||
                    (!hasCard && limit) ||
                    (propose &&
                        !limit &&
                        partialReturnOpen(row.starts_at, props.timezone)))
            );
        }) ?? [];
    // Keep the announcement mounted when the last answer removes its record.
    const [opened, setOpened] = useState(false);
    if (!opened) {
        if (!props.returnOutcome && (!items.length || resource.error))
            return null;
        setOpened(true);
    }
    const Check = hasCard ? OutagesCheck : ForecastCheck;
    return <Check {...props} resource={resource} items={items} />;
}
