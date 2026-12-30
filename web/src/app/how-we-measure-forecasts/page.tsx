import { MethodologyPage } from "@/features/public-site/methodology-page";
import { tryRequestBundle } from "@/lib/content/request";
import {
    hasTurkishMethodologyGuide,
    methodologyMetadata,
} from "@/lib/methodology-metadata";

export const dynamic = "force-dynamic";

export function generateMetadata() {
    return methodologyMetadata(hasTurkishMethodologyGuide(tryRequestBundle()));
}

export default function Page() {
    return <MethodologyPage />;
}
