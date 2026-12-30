import { TrialPage } from "@/features/public-site/trial-page";
import { trialMetadata } from "@/lib/trial-metadata";

export const dynamic = "force-dynamic";

export function generateMetadata() {
    return trialMetadata("tr");
}

export default function TurkishTrialPage() {
    return <TrialPage language="tr" />;
}
