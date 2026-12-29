import { TimestampAlignmentPage } from "@/features/public-site/timestamp-alignment-page";
import { timestampAlignmentMetadata } from "@/lib/timestamp-alignment-metadata";

export const metadata = timestampAlignmentMetadata();

export default function Page() {
    return <TimestampAlignmentPage />;
}
