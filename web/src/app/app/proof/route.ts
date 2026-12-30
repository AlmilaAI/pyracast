import { headers } from "next/headers";
import { NextResponse } from "next/server";
import { isLanguage } from "@/i18n/language";
import { languageHeader } from "@/i18n/request-language";
import { renderProofViewerDocument } from "@/features/proof-viewer/document";

export const dynamic = "force-dynamic";

export async function GET() {
    const headerStore = await headers();
    const rawLanguage = headerStore.get(languageHeader);
    const language = isLanguage(rawLanguage) ? rawLanguage : "en";
    const nonce = headerStore.get("x-nonce") ?? "";
    const html = renderProofViewerDocument(language, nonce);

    return new NextResponse(html, {
        status: 200,
        headers: {
            "Content-Type": "text/html; charset=utf-8",
            "Cache-Control": "private, no-store",
            "Referrer-Policy": "no-referrer",
            "X-Robots-Tag": "noindex, nofollow",
            "X-Content-Type-Options": "nosniff",
            Vary: "Accept-Language, Cookie",
        },
    });
}
