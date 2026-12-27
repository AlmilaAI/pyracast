import { buildAtomFeed } from "@/lib/content/feed";
import { marketFile } from "@/lib/content/market-file";
import { tryReadBundle } from "@/lib/content/store";
import { plantDay } from "@/lib/format/time";

export const dynamic = "force-dynamic";

export function GET() {
    const bundle = marketFile() && tryReadBundle();
    if (!bundle) {
        return new Response("Content unavailable", {
            status: 503,
            headers: {
                "Content-Type": "text/plain; charset=utf-8",
                "Retry-After": "60",
                "Cache-Control": "no-store",
                "X-Robots-Tag": "noindex, nofollow",
            },
        });
    }
    return new Response(
        buildAtomFeed(
            bundle.articles,
            bundle.ruleData,
            plantDay("Europe/Istanbul"),
        ),
        {
            headers: {
                "Content-Type": "application/atom+xml; charset=utf-8",
                "Cache-Control": "public, max-age=300",
            },
        },
    );
}
