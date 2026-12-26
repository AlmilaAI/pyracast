import { GuideIndex } from "@/features/public-site/guide-index";
import { publicMetadata } from "@/lib/public-metadata";

export const metadata = publicMetadata("tr", "guideIndex");

export default function Page() {
    return <GuideIndex />;
}
