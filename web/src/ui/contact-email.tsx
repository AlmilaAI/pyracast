import { Fragment } from "react";
import { contactEmail } from "@/lib/public-metadata";

// Cloudflare rewrites e-mail addresses in served HTML, which breaks hydration; it leaves alone what
// stands between these comments.
// https://developers.cloudflare.com/waf/tools/scrape-shield/email-address-obfuscation/
const protectedLink = `<!--email_off--><a href="mailto:${contactEmail}">${contactEmail}</a><!--/email_off-->`;

export function ContactEmail() {
    return <span dangerouslySetInnerHTML={{ __html: protectedLink }} />;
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
