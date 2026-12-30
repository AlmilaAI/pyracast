import { MethodologyPage } from "@/features/public-site/methodology-page";
import { tryRequestBundle } from "@/lib/content/request";
import {
    hasTurkishMethodologyGuide,
    methodologyMetadata,
} from "@/lib/methodology-metadata";

export const dynamic = "force-dynamic";

export async function generateMetadata() {
    return methodologyMetadata(
        hasTurkishMethodologyGuide(await tryRequestBundle()),
    );
}

export default function Page() {
    return <MethodologyPage />;
}
