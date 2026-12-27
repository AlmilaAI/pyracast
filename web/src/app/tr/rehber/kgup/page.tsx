import Instrument, { kgupParts } from "@/features/public-site/kgup-instrument";
import { GuideRoute, guideMetadata } from "@/features/public-site/guide-route";
import { guidePath, instrumentSlugs } from "@/lib/content/paths";

export const dynamic = "force-dynamic";
const path = guidePath(instrumentSlugs["kgup-instrument"]);

export function generateMetadata() {
    return guideMetadata(path);
}

export default function Page() {
    return <GuideRoute path={path} instrument={Instrument} parts={kgupParts} />;
}
