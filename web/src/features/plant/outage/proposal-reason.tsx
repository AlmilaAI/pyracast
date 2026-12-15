import { useTranslations } from "next-intl";
import { TextAreaField } from "@/ui/form";

export function ProposalReason() {
    const t = useTranslations("ChangeRequests");
    return (
        <TextAreaField
            label={t("optionalReason")}
            name="reason"
            maxLength={500}
        />
    );
}
