import { TrialPage } from "@/features/public-site/trial-page";
import { trialMetadata } from "@/lib/trial-metadata";

export const metadata = trialMetadata("en");

export default function EnglishTrialPage() {
    return <TrialPage language="en" />;
}
