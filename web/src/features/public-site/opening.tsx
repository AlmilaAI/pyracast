"use client";
import { type ReactNode, useRef, useState } from "react";
import { PlantFinder } from "./plant-finder";
import type { PlantFinderCopy } from "./plant-finder-copy";
import { type Plant } from "./match-plant";
import { knownProvince, loadProvinces } from "./places";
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
    const [chosen, setChosen] = useState<Plant | null>(null);
    const [manualPlace, setManualPlace] = useState<Place | null>(null);
    const [plantCity, setPlantCity] = useState<Place | null>(null);
    const [provErr, setProvErr] = useState(false);
    const tokenRef = useRef(0);

    function resolvePlantProvince(provinceName: string, token: number) {
        const direct = knownProvince(provinceName);
        if (direct) {
            setPlantCity(direct);
            setProvErr(false);
            return;
        }
        setPlantCity(null);
        setProvErr(false);
        void loadProvinces()
            .then(() => {
                if (tokenRef.current !== token) return;
                setPlantCity(knownProvince(provinceName));
                setProvErr(false);
            })
            .catch(() => {
                if (tokenRef.current !== token) return;
                setProvErr(true);
            });
    }

    function choose(next: Plant | null) {
        const token = ++tokenRef.current;
        setChosen(next);
        if (!next) {
            setPlantCity(null);
            setProvErr(false);
            return;
        }
        resolvePlantProvince(next.province, token);
    }

    function selectPlace(next: Place) {
        ++tokenRef.current;
        setProvErr(false);
        setManualPlace(next);
        setPlantCity(null);
    }

    function retryProvince() {
        if (!chosen) return;
        resolvePlantProvince(chosen.province, ++tokenRef.current);
    }

    const activePlace = plantCity ?? manualPlace ?? place;
    const finder = { tr, copy: finderCopy, chosen, choose };

    return (
        <>
            <section className={styles.hero} data-solar-opening="">
                <div className={styles.wrap}>
                    <div className={styles.lead} data-solar-lead="">
                        {lead}
                        <PlantFinder {...finder} />
                        {elsewhere}
                    </div>
                </div>
                <Daylight
                    d={[
                        activePlace,
                        place,
                        selectPlace,
                        chosen?.eic ?? "",
                        provErr,
                        retryProvince,
                        tr,
                        initial,
                    ]}
                />
            </section>
            {children}
            <SiteClose tr={tr} copy={finderCopy} selection={finder}>
                {contact}
            </SiteClose>
        </>
    );
}
