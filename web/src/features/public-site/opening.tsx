"use client";
import { type ReactNode, useState } from "react";
import { PlantFinder } from "./plant-finder";
import type { PlantFinderCopy } from "./plant-finder-copy";
import { type Plant } from "./match-plant";
import { province } from "./places";
import { type Place } from "./solar";
import { Daylight } from "./daylight";
import { SiteClose } from "./site-close";
import styles from "./home.module.css";

export function Opening({
    tr,
    finderCopy,
    initial,
    place,
    children,
    lead,
    elsewhere,
    contact,
}: {
    tr: boolean;
    finderCopy: PlantFinderCopy;
    initial: number;
    place: Place;
    children: ReactNode;
    lead: ReactNode;
    elsewhere: ReactNode;
    contact: ReactNode;
}) {
    const [chosen, choose] = useState<Plant | null>(null);
    const finder = { tr, copy: finderCopy, chosen, choose };
    return (
        <>
            <section className={styles.opening} data-solar-opening="">
                <div className={styles.wrap}>
                    <div className={styles.lead} data-solar-lead="">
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
            <SiteClose tr={tr} copy={finderCopy} selection={finder}>
                {contact}
            </SiteClose>
        </>
    );
}
