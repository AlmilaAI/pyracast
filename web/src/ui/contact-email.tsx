import { Fragment } from "react";
import { contactEmail } from "@/lib/public-metadata";

type Draft = { subject: string; body: string };

function draftQuery({ subject, body }: Draft) {
    // RFC 6068 separates the lines of a body by %0D%0A.
    const lines = body.replaceAll("\n", "\r\n");
    return `?subject=${encodeURIComponent(subject)}&amp;body=${encodeURIComponent(lines)}`;
}

// Cloudflare rewrites e-mail addresses in served HTML, which breaks hydration; it leaves alone what
// stands between these comments.
// https://developers.cloudflare.com/waf/tools/scrape-shield/email-address-obfuscation/
export function ContactEmail({
    label = contactEmail,
    draft,
}: {
    label?: string;
    draft?: Draft;
}) {
    const address = `mailto:${contactEmail}${draft ? draftQuery(draft) : ""}`;
    const link = `<!--email_off--><a href="${address}">${label}</a><!--/email_off-->`;
    return <span dangerouslySetInnerHTML={{ __html: link }} />;
}

export function ContactText({ text }: { text: string }) {
    const parts = text.split(contactEmail);
    return (
        <>
            {parts.map((part, index) => (
                <Fragment key={index}>
                    {index > 0 && <ContactEmail />}
                    {part}
                </Fragment>
            ))}
        </>
    );
}
