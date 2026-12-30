import credit from "@/lib/forecast-credits.json";
import { formatDay } from "@/lib/format/time";
import { dataSourcesUpdated } from "@/lib/public-metadata";
import { TitledPage } from "./article-page";
import { homeCopy, type PublicLanguage } from "./home-copy";
import catalogue from "./data-sources.json";
import styles from "./data-sources.module.css";

type Source = Record<PublicLanguage, string> & {
    id: string;
    name: string;
    products: string[];
    notice?: string;
    links: Partial<Record<string, string>>;
};
const sources: Source[] = catalogue;

function terms(row: Source) {
    const links = { ...row.links };
    if (row.id === "ecmwf") Object.assign(links, credit.links);
    if (["google", "open-meteo", "eumetsat", "dwd"].includes(row.id))
        links["CC BY 4.0"] = credit.links["CC BY 4.0"];
    return Object.entries(links).map(([label, url]) => (
        <a key={label} href={url}>
            {label}
        </a>
    ));
}

export function DataSources({ language }: { language: PublicLanguage }) {
    const tr = language === "tr";
    const copy = homeCopy[language];
    const headings = tr
        ? ["Kaynak", "Veri ve atıf", "Koşullar ve bağlantılar"]
        : ["Source", "Data and credit", "Terms and links"];
    return (
        <TitledPage
            language={language}
            page="data-sources"
            title={copy.dataSources}
            dated={
                <>
                    {copy.updated}{" "}
                    <time dateTime={dataSourcesUpdated}>
                        {formatDay(language, dataSourcesUpdated)}
                    </time>
                </>
            }
        >
            <table aria-label={copy.dataSources} className={styles.sources}>
                <thead>
                    <tr>
                        {headings.map((title) => (
                            <th scope="col" key={title}>
                                {title}
                            </th>
                        ))}
                    </tr>
                </thead>
                <tbody>
                    {sources.map((row) => (
                        <tr key={row.id} id={row.id}>
                            <th scope="row">{row.name}</th>
                            <td>
                                {row.id === "ecmwf" && (
                                    <p lang="en">
                                        <strong>{credit.ecmwf}</strong>
                                    </p>
                                )}
                                {row.id === "google" && (
                                    <p lang="en">{credit.access}</p>
                                )}
                                <p>{row[language]}</p>
                                {row.notice && <p lang="en">{row.notice}</p>}
                                {row.id === "google" && (
                                    <p lang="en">{credit.google}</p>
                                )}
                                {row.id !== "epias" && (
                                    <p className={styles.label}>
                                        {tr
                                            ? "İşlenmiş veri"
                                            : "Processed data"}
                                    </p>
                                )}
                            </td>
                            <td>{terms(row)}</td>
                        </tr>
                    ))}
                </tbody>
            </table>
        </TitledPage>
    );
}
