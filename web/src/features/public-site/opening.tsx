"use client";
import { type ReactNode, useState } from "react";
import { PlantFinder } from "./plant-finder";
import { type Plant } from "./match-plant";
import { province } from "./places";
import { type Place } from "./solar";
import { Daylight } from "./daylight";
import styles from "./home.module.css";

export function Opening({
    tr,
    initial,
    place,
    children,
    contact,
}: {
    tr: boolean;
    initial: number;
    place: Place;
    children: ReactNode;
    contact: ReactNode;
}) {
    const [chosen, choose] = useState<Plant | null>(null);
    return (
        <section className={styles.opening}>
            <div className={styles.wrap}>
                <div className={styles.lead}>
                    {children}
                    <PlantFinder tr={tr} chosen={chosen} choose={choose} />
                    {contact}
                </div>
            </div>
            <Daylight
                place={chosen ? province(chosen.province) : place}
                initial={initial}
                tr={tr}
            />
        </section>
    );
}
