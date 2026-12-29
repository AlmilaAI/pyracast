import { readFileSync } from "node:fs";
import path from "node:path";
import { resolveCurrentDir } from "@/lib/content/store";

export const dynamic = "force-dynamic";

const mediaFile = /^[a-z0-9][a-z0-9._-]{0,120}\.(webp|png|jpe?g|svg)$/;
const mimeByExt: Record<string, string> = {
    webp: "image/webp",
    png: "image/png",
    jpg: "image/jpeg",
    jpeg: "image/jpeg",
    svg: "image/svg+xml",
};

const notFoundHeaders = { "Cache-Control": "no-store" };

export async function GET(
    _request: Request,
    { params }: { params: Promise<{ file: string }> },
) {
    const { file } = await params;
    const match = mediaFile.exec(file);
    const dir = resolveCurrentDir();
    if (!match || !dir)
        return new Response("Not found", {
            status: 404,
            headers: notFoundHeaders,
        });
    const target = path.join(dir, "media", file);
    try {
        const bytes = readFileSync(target);
        return new Response(bytes, {
            headers: {
                "Content-Type":
                    mimeByExt[match[1] ?? ""] ?? "application/octet-stream",
                "Cache-Control": "public, max-age=3600",
                "Content-Security-Policy": "default-src 'none'",
                "X-Content-Type-Options": "nosniff",
            },
        });
    } catch {
        return new Response("Not found", {
            status: 404,
            headers: notFoundHeaders,
        });
    }
}
