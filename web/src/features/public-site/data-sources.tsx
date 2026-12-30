import { formatDay } from "@/lib/format/time";
import { ContactEmail } from "@/ui/contact-email";
import { ArticlePage } from "./article-page";
import catalogue from "./data-sources.json";
import { homeCopy, type PublicLanguage } from "./home-copy";
import styles from "./legal-page.module.css";

type Source = Record<PublicLanguage, string> & {
    id: string;
    name: string;
    credit: string;
    notice?: string;
    links: Partial<Record<string, string>>;
};
const sources: Source[] = catalogue.sources;

function linked(text: string) {
    return text.split(/(https:\/\/[^\s,]+[^\s,.])/u).map((part, index) =>
        index % 2 ? (
            <a key={index} href={part}>
                {part}
            </a>
        ) : (
            part
        ),
    );
}

function SourceRow({
    source,
    language,
}: {
    source: Source;
    language: PublicLanguage;
}) {
    const { columns, fullNotice } = catalogue.copy[language];
    const cells = [
        source[language],
        <>
            <span lang={source.id === "epias" ? "tr" : "en"}>
                {source.credit}
            </span>
            {source.notice && (
                <>
                    {" "}
                    <a href={`#notice-${source.id}`}>{fullNotice}</a>
                </>
            )}
        </>,
        <span className={styles.cellLinks}>
            {Object.entries(source.links).map(([label, href]) => (
                <a key={label} href={href} lang="en">
                    {label}
                </a>
            ))}
        </span>,
    ];
    return (
        <tr>
            <th scope="row">{source.name}</th>
            {cells.map((cell, index) => (
                <td key={columns[index + 1]}>
                    <span className={styles.cellLabel} aria-hidden="true">
                        {columns[index + 1]}
                    </span>
                    <span className={styles.cellValue}>{cell}</span>
                </td>
            ))}
        </tr>
    );
}

export function DataSources({ language }: { language: PublicLanguage }) {
    const site = homeCopy[language];
    const copy = catalogue.copy[language];
    return (
        <ArticlePage
            language={language}
            page="data-sources"
            title={site.dataSources}
            intro={<p>{copy.intro}</p>}
            dated={
                <>
                    {site.updated}:{" "}
                    <time dateTime={catalogue.updated}>
                        {formatDay(language, catalogue.updated)}
                    </time>
                </>
            }
            sections={[
                {
                    id: "sources",
                    title: copy.sources,
                    content: (
                        <table className={styles.legalTable}>
                            <thead>
                                <tr>
                                    {copy.columns.map((column) => (
                                        <th key={column} scope="col">
                                            {column}
                                        </th>
                                    ))}
                                </tr>
                            </thead>
                            <tbody>
                                {sources.map((source) => (
                                    <SourceRow
                                        key={source.id}
                                        source={source}
                                        language={language}
                                    />
                                ))}
                            </tbody>
                        </table>
                    ),
                },
                {
                    id: "notices",
                    title: copy.notices,
                    content: (
                        <>
                            <p>{copy.processed}</p>
                            <table className={styles.legalTable}>
                                <thead>
                                    <tr>
                                        <th scope="col">{copy.columns[0]}</th>
                                        <th scope="col">{copy.fullNotice}</th>
                                    </tr>
                                </thead>
                                <tbody>
                                    {sources.map(
                                        ({ id, name, notice }) =>
                                            notice && (
                                                <tr
                                                    key={id}
                                                    id={`notice-${id}`}
                                                >
                                                    <th scope="row">{name}</th>
                                                    <td lang="en">
                                                        <span
                                                            className={
                                                                styles.cellSmall
                                                            }
                                                        >
                                                            {linked(notice)}
                                                        </span>
                                                    </td>
                                                </tr>
                                            ),
                                    )}
                                </tbody>
                            </table>
                        </>
                    ),
                },
            ]}
            closing={
                <p>
                    {site.contact}: <ContactEmail />
                </p>
            }
        />
    );
}
