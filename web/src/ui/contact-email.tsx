import { Fragment } from "react";
import { contactEmail } from "@/lib/public-metadata";

function escapeHtml(value: string): string {
    return value
        .replaceAll("&", "&amp;")
        .replaceAll("<", "&lt;")
        .replaceAll(">", "&gt;")
        .replaceAll('"', "&quot;")
        .replaceAll("'", "&#39;");
}

// RFC 6068 §5: encode UTF-8 once with %20 spaces and %0D%0A body line breaks.
export function mailtoHref(draft?: {
    subject?: string;
    body?: string;
}): string {
    const params: string[] = [];
    if (draft?.subject !== undefined)
        params.push(`subject=${encodeURIComponent(draft.subject)}`);
    if (draft?.body !== undefined) {
        const normalized = draft.body.replace(/\r\n|\r|\n/gu, "\r\n");
        params.push(`body=${encodeURIComponent(normalized)}`);
    }
    const query = params.length > 0 ? `?${params.join("&")}` : "";
    return `mailto:${contactEmail}${query}`;
}

export function contactEmailMarkup({
    label = contactEmail,
    subject,
    body,
}: {
    label?: string;
    subject?: string;
    body?: string;
} = {}): string {
    const address = escapeHtml(mailtoHref({ subject, body }));
    return `<!--email_off--><a href="${address}">${escapeHtml(label)}</a><!--/email_off-->`;
}

// Cloudflare rewrites e-mail addresses in served HTML, which breaks hydration; it leaves alone what
// stands between these comments.
// https://developers.cloudflare.com/waf/tools/scrape-shield/email-address-obfuscation/
export function ContactEmail({
    label = contactEmail,
    subject,
    body,
}: {
    label?: string;
    subject?: string;
    body?: string;
}) {
    const link = contactEmailMarkup({ label, subject, body });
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
