import { useState } from "react";
import { rememberChosenPlant, signUpPath } from "@/lib/sign-up-path";
import { matchPlants, type Plant } from "./match-plant";
import styles from "./home.module.css";

type Directory =
    | { status: "idle" | "loading" | "failed" }
    | { status: "ready"; plants: Plant[] };

export function PlantFinder({
    tr,
    closing = false,
    chosen,
    choose,
}: {
    tr: boolean;
    closing?: boolean;
    chosen: Plant | null;
    choose: (plant: Plant | null) => void;
}) {
    const id = closing ? "last-plant" : "plant";
    const [directory, setDirectory] = useState<Directory>({ status: "idle" });
    const [query, setQuery] = useState("");
    const [open, setOpen] = useState(false);
    const [active, setActive] = useState(-1);
    const matches =
        directory.status === "ready"
            ? matchPlants(directory.plants, query)
            : [];
    const visible = open && directory.status === "ready";
    const signUp = signUpPath(tr ? "tr" : "en");
    const label = tr ? "Santralinizi bulun" : "Find your plant in Türkiye";
    function load() {
        setOpen(true);
        if (directory.status === "ready" || directory.status === "loading")
            return;
        setDirectory({ status: "loading" });
        void import("./licensed-plants.json").then(
            ({ default: plants }) => setDirectory({ status: "ready", plants }),
            () => setDirectory({ status: "failed" }),
        );
    }
    function pick(plant: Plant) {
        choose(plant);
        setOpen(false);
        setActive(-1);
        setQuery("");
    }
    return (
        <div className={styles.finder}>
            <div
                className={styles.search}
                onBlur={(event) => {
                    if (!event.currentTarget.contains(event.relatedTarget))
                        setOpen(false);
                }}
            >
                <label htmlFor={id}>{label}</label>
                <div className={styles.fieldWrap}>
                    <div className={styles.field}>
                        <svg
                            width="22"
                            height="22"
                            viewBox="0 0 24 24"
                            aria-hidden="true"
                            stroke="currentColor"
                            strokeWidth="1.8"
                            fill="none"
                        >
                            <circle cx="10" cy="10" r="7" />
                            <path d="M15 15l7 7" />
                        </svg>
                        <input
                            id={id}
                            name={id}
                            type="text"
                            role="combobox"
                            aria-expanded={visible}
                            aria-controls={id + "s"}
                            aria-autocomplete="list"
                            aria-activedescendant={
                                visible && matches[active]
                                    ? id + "-" + active
                                    : undefined
                            }
                            autoComplete="off"
                            placeholder={
                                tr
                                    ? "Santral adı veya EIC kodu"
                                    : "Plant name or EIC code"
                            }
                            value={
                                chosen
                                    ? chosen.name + " · " + chosen.province
                                    : query
                            }
                            onFocus={(event) => {
                                event.target.select();
                                if (!chosen) load();
                            }}
                            onClick={() => {
                                if (!chosen) load();
                            }}
                            onChange={(event) => {
                                setQuery(event.target.value.split(" · ")[0]!);
                                choose(null);
                                setActive(-1);
                                load();
                            }}
                            onKeyDown={(event) => {
                                const k = event.key;
                                if (k === "Escape") setOpen(false);
                                if (k === "Enter" && visible && matches.length)
                                    pick(matches[Math.max(active, 0)]!);
                                if (k === "ArrowDown" || k === "ArrowUp") {
                                    event.preventDefault();
                                    load();
                                    const next = Math.min(
                                        matches.length - 1,
                                        Math.max(
                                            0,
                                            active +
                                                (k === "ArrowDown" ? 1 : -1),
                                        ),
                                    );
                                    setActive(next);
                                    setOpen(true);
                                    requestAnimationFrame(() =>
                                        document
                                            .getElementById(id + "-" + next)
                                            ?.scrollIntoView({
                                                block: "nearest",
                                            }),
                                    );
                                }
                            }}
                        />
                        {(query || chosen) && (
                            <button
                                type="button"
                                aria-label={tr ? "Temizle" : "Clear"}
                                onClick={() => {
                                    choose(null);
                                    setQuery("");
                                    setActive(-1);
                                    load();
                                    document.getElementById(id)?.focus();
                                }}
                            >
                                ×
                            </button>
                        )}
                    </div>
                    <div
                        className={styles.results}
                        hidden={
                            !visible && !(open && directory.status === "failed")
                        }
                    >
                        <div
                            role="listbox"
                            id={id + "s"}
                            aria-label={label}
                            tabIndex={-1}
                        >
                            {visible &&
                                matches.map((plant, index) => (
                                    <button
                                        type="button"
                                        tabIndex={-1}
                                        key={plant.eic}
                                        role="option"
                                        id={id + "-" + index}
                                        aria-selected={index === active}
                                        onMouseDown={(e) => e.preventDefault()}
                                        onClick={() => pick(plant)}
                                    >
                                        <strong>{plant.name}</strong>
                                        <small>
                                            {plant.province} · {plant.eic}
                                        </small>
                                    </button>
                                ))}
                        </div>
                        <p role="status" className={styles.sr}>
                            {visible &&
                                (tr
                                    ? matches.length + " santral"
                                    : matches.length + " plants")}
                        </p>
                        <a href={signUp}>
                            {tr
                                ? "Listede yok mu? Hesap açın"
                                : "Not listed? Create an account"}
                        </a>
                    </div>
                </div>
            </div>
            {chosen && (
                <div className={styles.selected}>
                    <p>
                        {tr
                            ? "Santraliniz onaylanınca geçmiş günler için tahminimizi, gerçek üretiminizi ve varsa ilk KGÜP’ünüzü saat saat karşılaştırabilirsiniz."
                            : "Once your plant is approved, compare forecasts, actual output and your first filed schedule, where available, hour by hour."}
                    </p>
                    <a
                        href={signUpPath(tr ? "tr" : "en", chosen.eic)}
                        className={styles.action}
                        onClick={() =>
                            rememberChosenPlant(chosen.eic, chosen.name)
                        }
                    >
                        {tr
                            ? "Geçmiş günlerimi göster"
                            : "See my plant’s history"}{" "}
                        <span aria-hidden="true">→</span>
                    </a>
                </div>
            )}
            <small>
                {tr
                    ? "Ücretsiz deneme, taahhüt yok."
                    : "Free trial, no commitment."}
            </small>
            <a className={styles.fallback} href={signUp}>
                {tr ? "Ücretsiz deneyin" : "Start free trial"}
            </a>
        </div>
    );
}
