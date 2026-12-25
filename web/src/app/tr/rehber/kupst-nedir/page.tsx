import { KupstGuide } from "@/features/public-site/kupst-guide";
import { MarketArticleData } from "@/features/public-site/market-article-data";
import { plantDay } from "@/lib/format/time";
import { publicMetadata } from "@/lib/public-metadata";

export const metadata = publicMetadata("tr", "kupstGuide");

export default function Page() {
    return (
        <>
            <MarketArticleData page="kupstGuide" />
            <KupstGuide day={plantDay("Europe/Istanbul")} />
        </>
    );
}
