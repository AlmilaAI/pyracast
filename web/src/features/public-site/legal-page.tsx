import { homeCopy, type PublicLanguage } from "./home-copy";
import { formatDay } from "@/lib/format/time";
import { ContactEmail, ContactText } from "@/ui/contact-email";
import { ArticlePage } from "./article-page";
import type { LegalContent } from "./legal-copy";

function LegalText({
    paragraphs,
    bullets,
    links,
}: LegalContent["sections"][number]) {
    return (
        <>
            {paragraphs.map((paragraph) => (
                <p key={paragraph}>
                    <ContactText text={paragraph} />
                </p>
            ))}
            {bullets && (
                <ul>
                    {bullets.map((bullet) => (
                        <li key={bullet}>{bullet}</li>
                    ))}
                </ul>
            )}
            {links?.map((link) => (
                <p key={link.href}>
                    <a href={link.href}>{link.label}</a>
                </p>
            ))}
        </>
    );
}

export function LegalPage({
    language,
    kind,
    title,
    intro,
    updated,
    sections,
}: LegalContent & { language: PublicLanguage }) {
    const copy = homeCopy[language];
    return (
        <ArticlePage
            language={language}
            page={kind}
            title={title}
            intro={<p>{intro}</p>}
            dated={
                <>
                    {copy.updated}:{" "}
                    <time dateTime={updated}>
                        {formatDay(language, updated)}
                    </time>
                </>
            }
            sections={sections.map((section) => ({
                id: section.id,
                title: section.title,
                content: <LegalText {...section} />,
            }))}
            closing={
                <p>
                    {copy.contact}: <ContactEmail />
                </p>
            }
        />
    );
}
