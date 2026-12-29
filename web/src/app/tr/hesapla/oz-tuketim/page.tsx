import { SelfConsumptionPage } from "@/features/public-site/self-consumption-page";
import { selfConsumptionMetadata } from "@/lib/self-consumption-metadata";

export const metadata = selfConsumptionMetadata();

export default function Page() {
    return <SelfConsumptionPage />;
}
