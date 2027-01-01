import type { MetadataRoute } from "next";
import { siteOrigin } from "@/lib/public-metadata";

// A crawler named in a group ignores "*", so every group needs the same access.
const access = {
    allow: "/",
    disallow: ["/api/", "/admin/", "/health/"],
};

// We want assistants to find, cite and learn the public pages. "*" says nothing about training
// (draft-kelley-aipref-training-preference-signal). Google lists sites that "specifically allow"
// Google-Extended as eligible for Gemini and leaves open whether "*" is enough.
const assistants = [
    "OAI-SearchBot",
    "GPTBot",
    "Claude-SearchBot",
    "Claude-User",
    "ClaudeBot",
    "Google-Extended",
    "PerplexityBot",
    "Applebot",
    "Applebot-Extended",
    "Meta-WebIndexer",
    "meta-externalagent",
    "Amzn-SearchBot",
    "Amazonbot",
    "MistralAI-Index",
    "MistralAI-User",
    "MistralAI-Training",
    "DuckAssistBot",
    "Kimi-SearchBot",
    "KimiBot",
    "YouBot",
    "BraveSearchBot",
    "YandexAdditional",
    "CCBot",
    "__usage_ai-training",
];

export default function robots(): MetadataRoute.Robots {
    return {
        rules: [
            { userAgent: "*", ...access },
            { userAgent: assistants, ...access },
        ],
        sitemap: `${siteOrigin}/sitemap.xml`,
    };
}
