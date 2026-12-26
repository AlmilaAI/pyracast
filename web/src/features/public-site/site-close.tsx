"use client";

import { useState, type ReactNode } from "react";
import { PlantFinder } from "./plant-finder";
import type { Plant } from "./match-plant";
import styles from "./home.module.css";

type Selection = {
    chosen: Plant | null;
    choose: (plant: Plant | null) => void;
};

export function SiteClose({
    tr,
    selection,
    children,
}: {
    tr: boolean;
    selection?: Selection;
    children?: ReactNode;
}) {
    const [chosen, choose] = useState<Plant | null>(null);
    return (
        <section className={styles.close}>
            <PlantFinder
                tr={tr}
                {...(selection ?? { chosen, choose })}
                closing
            />
            {children}
        </section>
    );
}
