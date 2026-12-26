"use client";
import { useTranslations } from "next-intl";
import { useEffect, useRef, useState, type ComponentProps } from "react";
import { useApiQuery } from "@/lib/api/query";
import type { components } from "@/lib/schema";
import { Field } from "@/ui/form";
import { normalizeEic } from "@/lib/eic";
import { EicField } from "./plant-configuration-fields";
import styles from "./plant-code-entry.module.css";

type RegisteredPlant = components["schemas"]["RegisteredPlantOutput"];

const MINIMUM_LETTERS = 3;
const TYPING_PAUSE_MS = 300;

function PlantNameSearch({
    tenant,
    onChoose,
}: {
    tenant: number;
    onChoose: (plant: RegisteredPlant) => void;
}) {
    const t = useTranslations("PlantNameSearch");
    const [typed, setTyped] = useState("");
    const [wanted, setWanted] = useState("");
    const name = typed.trim().normalize("NFC");
    const longEnough = name.length >= MINIMUM_LETTERS;
    const searching = longEnough && wanted === name;
    useEffect(() => {
        const pause = setTimeout(() => setWanted(name), TYPING_PAUSE_MS);
        return () => clearTimeout(pause);
    }, [name]);
    const { data, error, retry } = useApiQuery(
        "/api/tenants/{tenant_id}/registered-plants/",
        { path: { tenant_id: tenant }, query: { name: wanted } },
        { enabled: searching, pauseAutomaticRefresh: true },
    );
    const plants = searching && !error ? (data?.plants ?? []) : [];

    function message() {
        if (!longEnough) return "";
        if (!searching) return t("searching");
        if (error) return `${error} ${t("orTypeTheCode")}`;
        if (!data) return t("searching");
        if (!data.list_held) return `${t("notReady")} ${t("orTypeTheCode")}`;
        if (!plants.length) return t("nothingFound");
        return t(data.more ? "moreFound" : "found", { count: plants.length });
    }

    return (
        <div className={styles.search}>
            <Field
                label={t("label")}
                name="registered_name"
                type="search"
                autoComplete="off"
                spellCheck={false}
                maxLength={100}
                hint={t("hint")}
                value={typed}
                onChange={(event) => setTyped(event.currentTarget.value)}
                onKeyDown={(event) => {
                    if (event.key !== "Enter") return;
                    // The form around it would send its other answers.
                    event.preventDefault();
                    setWanted(name);
                }}
            />
            <p role="status" className={styles.status}>
                {message()}
            </p>
            {searching && error && (
                <button type="button" className="text-button" onClick={retry}>
                    {t("retry")}
                </button>
            )}
            {plants.length > 0 && (
                <ul className={styles.results} aria-label={t("results")}>
                    {plants.map((plant) => (
                        <li key={`${plant.code} ${plant.name}`}>
                            <button
                                type="button"
                                className={styles.result}
                                onClick={() => {
                                    setTyped("");
                                    onChoose(plant);
                                }}
                            >
                                <span>{plant.name}</span>{" "}
                                <span className={styles.code}>
                                    {plant.code}
                                </span>
                            </button>
                        </li>
                    ))}
                </ul>
            )}
        </div>
    );
}

export function PlantCodeEntry({
    tenant,
    initial = "",
    onValueChange,
    onSelectRegistered,
    ...field
}: {
    tenant: number;
    onSelectRegistered?: (plant: RegisteredPlant | null) => void;
} & ComponentProps<typeof EicField>) {
    const t = useTranslations("PlantNameSearch");
    const [code, setCode] = useState(initial);
    const [choice, setChoice] = useState<{
        plant: RegisteredPlant;
        count: number;
    }>();
    const chosen = useRef<HTMLParagraphElement>(null);
    useEffect(() => {
        if (choice) chosen.current?.focus();
    }, [choice]);

    function change(next: string) {
        setCode(next);
        onValueChange?.(next);
        if (!choice || normalizeEic(next) !== choice.plant.code) {
            onSelectRegistered?.(null);
        }
    }

    return (
        <>
            <PlantNameSearch
                tenant={tenant}
                onChoose={(plant) => {
                    setChoice({ plant, count: (choice?.count ?? 0) + 1 });
                    setCode(plant.code);
                    onValueChange?.(plant.code);
                    onSelectRegistered?.(plant);
                }}
            />
            {choice && normalizeEic(code) === choice.plant.code && (
                <p ref={chosen} tabIndex={-1} className={styles.chosen}>
                    {t("chosen", { name: choice.plant.name })}
                </p>
            )}
            <EicField
                key={choice?.count ?? 0}
                {...field}
                initial={choice?.plant.code ?? initial}
                onValueChange={change}
            />
        </>
    );
}
