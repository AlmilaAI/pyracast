import { TrialPage } from "@/features/public-site/trial-page";
import { trialMetadata } from "@/lib/trial-metadata";

export const dynamic = "force-dynamic";

export function generateMetadata() {
    return trialMetadata("en");
}

export default function EnglishTrialPage() {
    return <TrialPage language="en" />;
}
