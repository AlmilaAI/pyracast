import { KupstCalculatorPage } from "@/features/public-site/kupst-calculator-page";
import { requestBundle } from "@/lib/content/request";
import { plantDay } from "@/lib/format/time";
import { publicMetadata } from "@/lib/public-metadata";

export const dynamic = "force-dynamic";
export const metadata = publicMetadata("tr", "kupstCalculator");

export default function Page() {
    const bundle = requestBundle();
    const guide = bundle.articles.find(
        (article) => article.meta.slug === "kupst-nedir",
    );
    return (
        <KupstCalculatorPage
            today={plantDay("Europe/Istanbul")}
            ruleData={bundle.ruleData}
            guide={guide}
        />
    );
}
