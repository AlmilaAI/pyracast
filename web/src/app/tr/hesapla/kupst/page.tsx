import { KupstCalculatorPage } from "@/features/public-site/kupst-calculator-page";
import { plantDay } from "@/lib/format/time";
import { publicMetadata } from "@/lib/public-metadata";

export const metadata = publicMetadata("tr", "kupstCalculator");

export default function Page() {
    return <KupstCalculatorPage today={plantDay("Europe/Istanbul")} />;
}
