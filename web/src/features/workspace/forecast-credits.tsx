import credit from "@/lib/forecast-credits.json";
import { DataSourcesLink } from "./data-sources-link";
import styles from "./forecast-credits.module.css";

export function ForecastCredits() {
    return (
        <div className={styles.credits}>
            <p lang="en">
                <strong>{credit.ecmwf}</strong>
            </p>
            <p>
                <DataSourcesLink />
                {Object.entries(credit.links).map(([label, url]) => (
                    <a key={label} href={url} lang="en">
                        {label}
                    </a>
                ))}
            </p>
            <p lang="en">
                {credit.access} · {credit.google}
            </p>
        </div>
    );
}
