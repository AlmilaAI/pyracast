import Instrument, {
    KupstFrame,
    kupstParts,
} from "@/features/public-site/kupst-instrument";
import { GuideRoute, guideMetadata } from "@/features/public-site/guide-route";
import { guidePath, instrumentSlugs } from "@/lib/content/paths";

export const dynamic = "force-dynamic";
const path = guidePath(instrumentSlugs["kupst-instrument"]);

export function generateMetadata() {
    return guideMetadata(path);
}

export default function Page() {
    return (
        <GuideRoute
            path={path}
            instrument={Instrument}
            frame={KupstFrame}
            parts={kupstParts}
        />
    );
}
