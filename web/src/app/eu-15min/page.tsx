import { Eu15Page } from "@/features/public-site/eu15-page";
import { eu15Metadata } from "@/lib/eu15-metadata";

export const metadata = eu15Metadata();

export default function Page() {
    return <Eu15Page />;
}
