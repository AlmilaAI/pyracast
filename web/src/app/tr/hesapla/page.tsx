import { CalculatorHubPage } from "@/features/public-site/calculator-hub-page";
import { publicMetadata } from "@/lib/public-metadata";

export const dynamic = "force-dynamic";
export const metadata = publicMetadata("tr", "calculatorHub");

export default function Page() {
    return <CalculatorHubPage />;
}
