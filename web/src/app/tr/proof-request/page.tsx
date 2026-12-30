import { ProofRequestPage } from "@/features/proof-request/proof-request-page";
import { proofRequestMetadata } from "@/lib/proof-request-metadata";

export const metadata = proofRequestMetadata("tr");

export default function Page() {
    return <ProofRequestPage language="tr" />;
}
