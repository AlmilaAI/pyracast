import { MethodologyPage } from "@/features/public-site/methodology-page";
import { methodologyMetadata } from "@/lib/methodology-metadata";

export const metadata = methodologyMetadata();

export default function Page() {
    return <MethodologyPage />;
}
