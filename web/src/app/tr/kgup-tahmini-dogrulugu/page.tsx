import { notFound } from "next/navigation";
import { KgupAccuracyPage } from "@/features/public-site/kgup-accuracy-page";
import { kgupAccuracyFile } from "@/lib/kgup-accuracy-file";
import { kgupAccuracyMetadata } from "@/lib/kgup-accuracy-metadata";

export const dynamic = "force-dynamic";

export function generateMetadata() {
    if (!kgupAccuracyFile) notFound();
    return kgupAccuracyMetadata("tr", kgupAccuracyFile);
}

export default function Page() {
    if (!kgupAccuracyFile) notFound();
    return <KgupAccuracyPage language="tr" file={kgupAccuracyFile} />;
}
