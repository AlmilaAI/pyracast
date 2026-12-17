"use client";
import dynamic from "next/dynamic";
import { useState } from "react";
import type { Loaded } from "@/lib/api/query";
import { sectionUnavailable } from "@/lib/on-demand";
import { isPartial } from "@/lib/outages";
import type { components } from "@/lib/schema";
import type { LossProps } from "./open-loss-check";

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
    const items =
        resource.data?.results.filter(
            (row) => row.status === "active" && isPartial(row.effect),
        ) ?? [];
    // Keep the announcement mounted when the last answer removes its record.
    const [opened, setOpened] = useState(false);
    if (!opened) {
        if (!props.returnOutcome && (!items.length || resource.error))
            return null;
        setOpened(true);
    }
    const Check = props.surface === "outages" ? OutagesCheck : ForecastCheck;
    return <Check {...props} resource={resource} items={items} />;
}
