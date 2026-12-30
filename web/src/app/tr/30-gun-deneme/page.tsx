import { TrialPage } from "@/features/public-site/trial-page";
import { trialMetadata } from "@/lib/trial-metadata";

export const metadata = trialMetadata("tr");

export default function TurkishTrialPage() {
    return <TrialPage language="tr" />;
}
