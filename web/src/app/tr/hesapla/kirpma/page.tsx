import { ClippingLabPage } from "@/features/public-site/clipping-lab-page";
import { clippingLabMetadata } from "@/lib/clipping-lab-metadata";

export const metadata = clippingLabMetadata();

export default function Page() {
    return <ClippingLabPage />;
}
