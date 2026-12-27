import { marketFile } from "@/lib/content/market-file";
export const dynamic = "force-dynamic";

export function GET() {
    const file = marketFile();
    return new Response(file?.raw ?? null, {
        status: file ? 200 : 503,
        headers: {
            "Content-Type": "application/json",
            "Cache-Control": "no-store",
        },
    });
}
