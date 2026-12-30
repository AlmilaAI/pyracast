import { DeviationPage } from "@/features/public-site/deviation-page";
import { deviationMetadata } from "@/lib/deviation-metadata";
export const metadata = deviationMetadata("tr");
export default function Page() {
    return <DeviationPage language="tr" />;
}
