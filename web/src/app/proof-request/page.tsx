import { ProofRequestPage } from "@/features/proof-request/proof-request-page";
import { proofRequestMetadata } from "@/lib/proof-request-metadata";

export const metadata = proofRequestMetadata("en");

export default function Page() {
    return <ProofRequestPage language="en" />;
}
