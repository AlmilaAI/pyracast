import type { Citation } from "@/lib/market-rules";
import type { ReactNode } from "react";
import styles from "./instrument.module.css";

export function StepRows({
    label,
    rows,
}: {
    label: string;
    rows: readonly {
        id: string;
        step: ReactNode;
        value: ReactNode;
        article?: Pick<Citation, "source" | "article">;
    }[];
}) {
    return (
        <table className={styles.steps} aria-label={label}>
            <thead>
                <tr>
                    <th scope="col">Adım</th>
                    <th scope="col">Değer</th>
                    <th scope="col">Dayanak</th>
                </tr>
            </thead>
            <tbody>
                {rows.map(({ id, step, value, article }) => (
                    <tr key={id}>
                        <th scope="row">{step}</th>
                        <td>{value}</td>
                        <td>
                            {article && (
                                <a href={article.source.url}>
                                    {article.article}
                                </a>
                            )}
                        </td>
                    </tr>
                ))}
            </tbody>
        </table>
    );
}
