import { contactEmail } from "@/lib/public-metadata";
import { ContactText } from "@/ui/contact-email";
import type { ForecastReason } from "./forecast-notice";

export function ForecastNoticeLine({
    reason,
    text,
}: {
    reason: ForecastReason;
    text: string;
}) {
    return (
        <>
            <p>{text}</p>
            {reason.remedy === "market_code_held" && (
                <p>
                    <ContactText text={contactEmail} />
                </p>
            )}
        </>
    );
}
