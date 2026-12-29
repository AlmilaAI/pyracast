import { OutageRipplePage } from "@/features/public-site/outage-ripple-page";
import { outageRippleMetadata } from "@/lib/outage-ripple-metadata";

export const metadata = outageRippleMetadata();

export default function Page() {
    return <OutageRipplePage />;
}
