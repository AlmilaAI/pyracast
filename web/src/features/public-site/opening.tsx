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
    lead,
    elsewhere,
    contact,
}: {
    tr: boolean;
    initial: number;
    place: Place;
    children: ReactNode;
    lead: ReactNode;
    elsewhere: ReactNode;
    contact: ReactNode;
}) {
    const [chosen, choose] = useState<Plant | null>(null);
    const finder = { tr, chosen, choose };
    return (
        <>
            <section className={styles.opening}>
                <div className={styles.wrap}>
                    <div className={styles.lead}>
                        {lead}
                        <PlantFinder {...finder} />
                        {elsewhere}
                    </div>
                </div>
                <Daylight
                    place={chosen ? province(chosen.province) : place}
                    plant={chosen?.eic ?? ""}
                    initial={initial}
                    tr={tr}
                />
            </section>
            {children}
            <section className={styles.close}>
                <PlantFinder {...finder} closing />
                {contact}
            </section>
        </>
    );
}
