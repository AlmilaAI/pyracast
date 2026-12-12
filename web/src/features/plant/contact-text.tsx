import { Fragment } from "react";
import { contactEmail } from "@/lib/public-metadata";

export function ContactText({ text }: { text: string }) {
    const parts = text.split(contactEmail);
    if (parts.length < 2) return <>{text}</>;
    return (
        <>
            {parts.map((part, index) => (
                <Fragment key={index}>
                    {index > 0 && (
                        <a href={`mailto:${contactEmail}`}>{contactEmail}</a>
                    )}
                    {part}
                </Fragment>
            ))}
        </>
    );
}
