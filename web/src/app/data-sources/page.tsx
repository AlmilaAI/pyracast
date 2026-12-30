import { DataSources } from "@/features/public-site/data-sources";
import { publicMetadata } from "@/lib/public-metadata";

export const metadata = publicMetadata("en", "data-sources");

export default function Page() {
    return <DataSources language="en" />;
}
