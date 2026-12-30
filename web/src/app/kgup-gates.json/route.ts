import type { NextRequest } from "next/server";
import { plantDay } from "@/lib/format/time";
import { isIsoDay } from "@/lib/market-rules";
import { kgupGatesForDay } from "@/features/public-site/kgup-instrument";

export const dynamic = "force-dynamic";

export async function GET(request: NextRequest) {
    const raw = request.nextUrl.searchParams.get("day");
    const day = raw ?? plantDay("Europe/Istanbul");
    if (!isIsoDay(day) || day < "2020-01-01" || day > "2100-12-31") {
        return Response.json(
            { error: "invalid day" },
            { status: 400, headers: { "Cache-Control": "no-store" } },
        );
    }
    const gates = await kgupGatesForDay(day);
    return Response.json(
        { gates },
        {
            status: gates.length ? 200 : 404,
            headers: { "Cache-Control": "no-store" },
        },
    );
}
