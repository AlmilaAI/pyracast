"use client";
import { useTranslations } from "next-intl";
import { useEffect, useEffectEvent, useState } from "react";
import { useApiQuery } from "@/lib/api/query";
import type { components } from "@/lib/schema";
import { Field } from "@/ui/form";
import styles from "./plant-find-step.module.css";

export type RegisteredPlantHit = components["schemas"]["RegisteredPlantOutput"];

const MINIMUM_LETTERS = 3;
const TYPING_PAUSE_MS = 300;

export function PlantFindStep({
    tenant,
    initialEic = "",
    onChoose,
    onManual,
}: {
    tenant: number;
    initialEic?: string;
    onChoose: (plant: RegisteredPlantHit) => void;
    onManual: () => void;
}) {
    const t = useTranslations("PlantOnboarding");
    const [{ typed, fromChoice }, setSearch] = useState({
        typed: initialEic,
        fromChoice: Boolean(initialEic),
    });
    const [wanted, setWanted] = useState(initialEic);
    const query = typed.trim().normalize("NFC");
    const longEnough = query.length >= MINIMUM_LETTERS;
    const searching = longEnough && wanted === query;

    useEffect(() => {
        const pause = setTimeout(() => setWanted(query), TYPING_PAUSE_MS);
        return () => clearTimeout(pause);
    }, [query]);

    const { data, error, retry } = useApiQuery(
        "/api/tenants/{tenant_id}/registered-plants/",
        { path: { tenant_id: tenant }, query: { name: wanted } },
        { enabled: searching, pauseAutomaticRefresh: true },
    );

    const plants = searching && !error ? (data?.plants ?? []) : [];
    const exactMatches = fromChoice
        ? plants.filter((plant) => plant.code === initialEic)
        : [];
    const exactMatch = exactMatches.length === 1 ? exactMatches[0] : undefined;
    const chooseMatch = useEffectEvent(onChoose);
    useEffect(() => {
        if (exactMatch) chooseMatch(exactMatch);
    }, [exactMatch]);

    function statusMessage(): string {
        if (!longEnough) return "";
        if (!searching) return t("findSearching");
        if (error) return `${error} ${t("findOrEnterManually")}`;
        if (!data) return t("findSearching");
        if (!data.list_held)
            return `${t("findListNotReady")} ${t("findOrEnterManually")}`;
        if (!plants.length) return t("findNothingFound");
        return t(data.more ? "findMoreFound" : "findFound", {
            count: plants.length,
        });
    }

    return (
        <div className={styles.wrapper}>
            <div className={styles.search}>
                <Field
                    label={t("findLabel")}
                    name="plant_search"
                    type="search"
                    autoComplete="off"
                    spellCheck={false}
                    maxLength={100}
                    hint={t("findHint")}
                    value={typed}
                    onChange={(event) =>
                        setSearch({
                            typed: event.currentTarget.value,
                            fromChoice: false,
                        })
                    }
                    onKeyDown={(event) => {
                        if (event.key !== "Enter") return;
                        event.preventDefault();
                        setWanted(query);
                    }}
                />
                <p role="status" className={styles.status}>
                    {statusMessage()}
                </p>
                {searching && error && (
                    <button
                        type="button"
                        className="text-button"
                        onClick={retry}
                    >
                        {t("tryAgain")}
                    </button>
                )}
                {plants.length > 0 && (
                    <ul
                        className={styles.results}
                        aria-label={t("findResults")}
                    >
                        {plants.map((plant) => {
                            const facts = plant.known_facts;
                            const displayName = facts?.name ?? plant.name;
                            const showOfficial =
                                Boolean(facts?.name) &&
                                facts!.name!.toLocaleLowerCase("tr") !==
                                    plant.name.toLocaleLowerCase("tr");
                            const meta = [
                                showOfficial ? plant.name : "",
                                facts?.province ?? "",
                            ]
                                .filter(Boolean)
                                .join(" · ");
                            return (
                                <li key={`${plant.code} ${plant.name}`}>
                                    <button
                                        type="button"
                                        className={styles.result}
                                        onClick={() => onChoose(plant)}
                                    >
                                        <span className={styles.resultMain}>
                                            <span className={styles.resultName}>
                                                {displayName}
                                            </span>
                                            {meta && (
                                                <span
                                                    className={styles.resultSub}
                                                >
                                                    {meta}
                                                </span>
                                            )}
                                        </span>
                                        <span className={styles.code}>
                                            {plant.code}
                                        </span>
                                    </button>
                                </li>
                            );
                        })}
                    </ul>
                )}
            </div>

            <div className={styles.manualBlock}>
                <button
                    type="button"
                    className="button secondary"
                    onClick={onManual}
                >
                    {t("notListedOrUnlicensed")}
                </button>
                <p className={styles.manualHint}>
                    {t("notListedOrUnlicensedHint")}
                </p>
            </div>
        </div>
    );
}
