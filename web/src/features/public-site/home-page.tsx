import { homeCopy, type PublicLanguage } from "./home-copy";
import exampleMail from "./example-mail.json";
import { SiteShell } from "./site-shell";
import { ContactEmail } from "@/ui/contact-email";
import styles from "./public-site.module.css";

function AskLink({ language }: { language: PublicLanguage }) {
    const { ask, askSubject, askBody } = homeCopy[language];
    return (
        <div className={styles.ask}>
            <p className={styles.askButton}>
                <ContactEmail
                    label={ask}
                    draft={{ subject: askSubject, body: askBody }}
                />
            </p>
            <p className={styles.askAddress}>
                <ContactEmail />
            </p>
        </div>
    );
}

function MorningMail({ language }: { language: PublicLanguage }) {
    const mail = exampleMail[language];
    return (
        <figure className={styles.mail}>
            <figcaption>{homeCopy[language].mailNote}</figcaption>
            <div className={styles.phone}>
                <div className={styles.mailHead}>
                    <strong>{mail.subject}</strong>
                    <span>Pyracast · 09:00</span>
                    <span className={styles.attachment}>{mail.attachment}</span>
                </div>
                <div
                    className={styles.message}
                    dangerouslySetInnerHTML={{ __html: mail.html }}
                />
            </div>
        </figure>
    );
}

export function HomePage({ language }: { language: PublicLanguage }) {
    const copy = homeCopy[language];
    return (
        <SiteShell language={language}>
            <main id="main-content" tabIndex={-1}>
                <div className={styles.home}>
                    <div className={styles.lead}>
                        <h1>{copy.title}</h1>
                        <p>{copy.intro}</p>
                        <AskLink language={language} />
                    </div>
                    <MorningMail language={language} />
                    <section
                        className={styles.answers}
                        aria-labelledby="answers-title"
                    >
                        <h2 id="answers-title">{copy.answersTitle}</h2>
                        {copy.answers.map((answer) => (
                            <article key={answer.title}>
                                <h3>{answer.title}</h3>
                                <p>{answer.text}</p>
                            </article>
                        ))}
                    </section>
                </div>
                <section className={styles.start} aria-labelledby="ask-title">
                    <div className={styles.startInner}>
                        <h2 id="ask-title">{copy.askTitle}</h2>
                        <div>
                            <p>{copy.askText}</p>
                            <AskLink language={language} />
                        </div>
                    </div>
                </section>
            </main>
        </SiteShell>
    );
}
