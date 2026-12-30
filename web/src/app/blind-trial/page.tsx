import { BlindTrialPage } from "@/features/public-site/blind-trial-page";
import { blindTrialMetadata } from "@/lib/blind-trial-metadata";

export const dynamic = "force-dynamic";

export function generateMetadata() {
    return blindTrialMetadata("en");
}

export default function Page() {
    return <BlindTrialPage language="en" />;
}
