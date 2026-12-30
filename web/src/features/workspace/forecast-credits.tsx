import type { Language } from "@/i18n/language";
import credit from "@/lib/forecast-credits.json";
import { publicPagePath } from "@/lib/public-paths";
import styles from "./forecast-credits.module.css";

export function ForecastCredits({ language }: { language: Language }) {
    const tr = language === "tr";
    return (
        <div className={styles.credits}>
            <p lang="en">
                <strong>{credit.ecmwf}</strong>
            </p>
            <p>
                {tr ? "İşlenmiş veri" : "Processed data"} ·{" "}
                {Object.entries(credit.links).map(([label, url]) => (
                    <a key={label} href={url} lang="en">
                        {label}
                    </a>
                ))}
                <a href={publicPagePath(language, "data-sources")}>
                    {tr ? "Veri kaynakları" : "Data sources"}
                </a>
            </p>
            <p lang="en">
                {credit.access} · {credit.google}
            </p>
        </div>
    );
}
