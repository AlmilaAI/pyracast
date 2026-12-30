import { monthResponse } from "@/lib/content/market-month";
export const dynamic = "force-dynamic";

export async function GET(
    request: Request,
    { params }: RouteContext<"/market-month/[month]">,
) {
    const { month } = await params;
    const url = new URL(request.url);
    if (url.pathname !== `/market-month/${month}/` || url.search)
        return new Response(null, {
            status: 404,
            headers: { "Cache-Control": "private, no-store" },
        });
    return monthResponse(month);
}
