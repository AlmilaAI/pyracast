"use client";

import { caseFragment } from "../case-fragment";
import { useCase } from "./case";
import { imbalanceFields } from "./model";

export function OwnImbalance({ path }: { path: string }) {
    const { view } = useCase();
    if (view.show === "example" || !view.canOpenImbalance || !view.direction)
        return null;
    return (
        <a href={path + caseFragment(imbalanceFields(view))}>
            Sizin saatinizin dengesizliğini hesaplayın (satış = plan) →
        </a>
    );
}
