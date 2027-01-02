import type { Language } from "@/i18n/language";
import { proofRequestPath } from "@/lib/proof-request-metadata";
import { signUpPath } from "@/lib/sign-up-path";
import { homeCopy } from "../home-copy";
import styles from "./home.module.css";
import { Icon } from "./icon";

export function Plants({ language }: { language: Language }) {
    const { title, head, rows, actions, request } =
        homeCopy[language].home.plants;
    const targets = { signUp: signUpPath(language), contact: "#contact" };
    return (
        <section id="plants-info" className={styles.section}>
            <div className={styles.heading}>
                <h2>{title}</h2>
                <a className={styles.link} href={proofRequestPath(language)}>
                    {request}
                    <Icon name="arrow" />
                </a>
            </div>
            <table className={styles.types}>
                <thead>
                    <tr>
                        {head.map((label) => (
                            <th key={label} scope="col">
                                {label}
                            </th>
                        ))}
                    </tr>
                </thead>
                <tbody>
                    {rows.map(({ name, need, charge, action }) => {
                        const target = action as
                            keyof typeof targets | undefined;
                        return (
                            <tr key={name}>
                                <th scope="row">
                                    {name}{" "}
                                    {target && (
                                        <a href={targets[target]}>
                                            {actions[target]}
                                        </a>
                                    )}
                                </th>
                                <td>{need}</td>
                                <td>{charge}</td>
                            </tr>
                        );
                    })}
                </tbody>
            </table>
        </section>
    );
}
