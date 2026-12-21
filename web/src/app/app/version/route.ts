import { NextResponse } from "next/server";

export const dynamic = "force-dynamic";

export function GET() {
    return NextResponse.json(
        { build: process.env.NEXT_PUBLIC_APP_BUILD ?? "" },
        { headers: { "Cache-Control": "private, no-store" } },
    );
}
