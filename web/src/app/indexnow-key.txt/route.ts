import { readFileSync } from "node:fs";
import path from "node:path";
import { resolveCurrentDir } from "@/lib/content/store";

export const dynamic = "force-dynamic";

const keyPattern = /^[A-Za-z0-9-]{8,128}$/;

export function GET() {
    const dir = resolveCurrentDir();
    if (!dir) return new Response("Not found", { status: 404 });
    let key: string;
    try {
        key = readFileSync(path.join(dir, "indexnow-key.txt"), "utf8").trim();
    } catch {
        return new Response("Not found", { status: 404 });
    }
    if (!keyPattern.test(key)) {
        return new Response("Not found", { status: 404 });
    }
    return new Response(`${key}\n`, {
        headers: {
            "Content-Type": "text/plain; charset=utf-8",
            "Cache-Control": "public, max-age=3600",
            "X-Content-Type-Options": "nosniff",
        },
    });
}
