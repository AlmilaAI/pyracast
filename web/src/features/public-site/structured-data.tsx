import { headers } from "next/headers";

export async function StructuredData({ data }: { data: object }) {
    const nonce = (await headers()).get("x-nonce") ?? undefined;
    return (
        <script type="application/ld+json" nonce={nonce}>
            {JSON.stringify({
                "@context": "https://schema.org",
                ...data,
            }).replaceAll("<", "\\u003c")}
        </script>
    );
}
