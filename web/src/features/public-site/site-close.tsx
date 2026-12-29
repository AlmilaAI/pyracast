"use client";

import { useState, type ReactNode } from "react";
import { PlantFinder } from "./plant-finder";
import type { PlantFinderCopy } from "./plant-finder-copy";
import type { Plant } from "./match-plant";
import styles from "./plant-finder.module.css";

type Selection = {
    chosen: Plant | null;
    choose: (plant: Plant | null) => void;
};

export function SiteClose({
    tr,
    copy,
    selection,
    children,
}: {
    tr: boolean;
    copy: PlantFinderCopy;
    selection?: Selection;
    children?: ReactNode;
}) {
    const [chosen, choose] = useState<Plant | null>(null);
    return (
        <section className={styles.close}>
            <PlantFinder
                tr={tr}
                copy={copy}
                {...(selection ?? { chosen, choose })}
                closing
            />
            {children}
        </section>
    );
}
