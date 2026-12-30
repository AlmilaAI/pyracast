import { GuideIndex } from "@/features/public-site/guide-index";
import { requestBundle } from "@/lib/content/request";
import { plantDay } from "@/lib/format/time";
import { publicMetadata } from "@/lib/public-metadata";

export const dynamic = "force-dynamic";
export const metadata = publicMetadata("tr", "guideIndex");

export default async function Page() {
    const bundle = await requestBundle();
    return (
        <GuideIndex
            articles={bundle.articles}
            ruleData={bundle.ruleData}
            day={plantDay("Europe/Istanbul")}
        />
    );
}
